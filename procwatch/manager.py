from __future__ import annotations
import asyncio
import logging
import os
import shlex
import signal
import time
import re
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Iterable, Optional, TypedDict
from weakref import WeakSet

from config import AppConfig, ProcConfig, ProxyConfig
from gateway import (
    CLASS_LINK,
    CLASS_USAGE,
    GatewayBudget,
    classify_start_output,
)

logger = logging.getLogger("procwatch.manager")

# Cap on the start-action live-output buffer. Its siblings are bounded
# (_proc_tail=500, ProxyRunner._log=200); this one must be too, or a long or
# flapping session grows it without limit (BUG-07).
_LIVE_MAX_LINES = 2000


class State(str, Enum):
    STOPPED = "STOPPED"
    RESETTING = "RESETTING"
    STARTING = "STARTING"
    LINKING = "LINKING"
    RUNNING = "RUNNING"
    DEGRADED = "DEGRADED"
    STOPPING = "STOPPING"
    FAILED = "FAILED"


class ProxyState(str, Enum):
    STOPPED = "STOPPED"
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    FAILED = "FAILED"


# ── secret redaction ─────────────────────────────────────────────────────────

_SECRET_ENV_VARS = (
    "CHECKPOINT_VPN_PASSWORD",
    "CHECKPOINT_VPN_OTP",
    "CHECKPOINT_VPN_TOTP_SECRET",
    "FORTI_VPN_PASSWORD",
)

# ── response TypedDicts ────────────────────────────────────────────────────────


class ActionLogDict(TypedDict):
    action: str
    timestamp: float
    result: Optional[dict]


class ProxyStatusDict(TypedDict):
    name: str
    state: str
    listening: bool
    listen: Optional[int]
    uptime: Optional[float]
    restarts: int
    detached: bool
    last_error: Optional[str]
    log: list[str]


class LinkProbeDict(TypedDict):
    command: str
    ok: Optional[bool]
    output: Optional[str]


# ── command-result return-code constants ───────────────────────────────────────

RC_GATEWAY_COOLDOWN = 75
RC_OTP_REUSED = 76
RC_TIMEOUT = -1


def rc_to_http(rc: int, output: str, retry_after: float = 0.0) -> tuple[int, dict]:
    """Single refusal channel (FEA-02): gateway-budget rc 75/76 become HTTP 429
    with the same detail shape as the API pre-check; everything else stays a
    normal 200 (ok:false when rc != 0). Lives here so it is testable without
    importing the FastAPI app."""
    if rc in (RC_GATEWAY_COOLDOWN, RC_OTP_REUSED):
        return 429, {
            "detail": {
                "reason": "gateway_refused",
                # Cooldown is a timer; OTP reuse means "wait for the next code".
                "retry_after": (int(retry_after) + 1 if rc == RC_GATEWAY_COOLDOWN else None),
                "message": output,
            }
        }
    if rc == 0:
        return 200, {"ok": True, "returncode": 0, "output": output}
    return 200, {"ok": False, "returncode": rc, "output": output}


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

# Lines the web UI does not need. The VPN client's own debug tracing and its
# repeated certificate warning drown out the few lines that matter.
_NOISE_RE = re.compile(r"(\bDEBUG\b|\bTRACE\b|Disabling all certificate checks)")


def is_noise(line: str) -> bool:
    # A line carrying the failure marker must survive into `combined` for
    # classify_start_output, even when it also contains DEBUG/TRACE.
    if "ERROR:" in line:
        return False
    return bool(_NOISE_RE.search(line))


def strip_ansi(text: str) -> str:
    """Colour codes from snx-rs/openfortivpn render as garbage in the web UI."""
    return _ANSI_RE.sub("", text)


class Redactor:
    """Masks credentials that leak into command output (pty echo, verbose clients)."""

    def __init__(self):
        self._extra: set[str] = set()
        self._env_names: set[str] = set()
        self._extra_cache: tuple[str, ...] = ()
        self._extra_valid: bool = True

    def add(self, secret: Optional[str]):
        if secret and len(secret) >= 4:
            self._extra.add(secret)
            self._extra_valid = False

    def register_env_names(self, names: Iterable[str]):
        """Register additional env-var names whose values should be redacted."""
        for name in names:
            if name:
                self._env_names.add(name)

    def _secrets(self) -> Iterable[str]:
        # Env vars are scanned fresh each call (they can change between calls);
        # _extra is cached and invalidated only when add() registers a new value.
        for var in _SECRET_ENV_VARS:
            val = os.environ.get(var)
            if val and len(val) >= 4:
                yield val
        for name in self._env_names:
            val = os.environ.get(name)
            if val and len(val) >= 4:
                yield val
        if not self._extra_valid:
            self._extra_cache = tuple(self._extra)
            self._extra_valid = True
        yield from self._extra_cache

    def __call__(self, text: str) -> str:
        if not text:
            return text
        text = strip_ansi(text)
        for secret in self._secrets():
            if secret in text:
                # Short numeric secrets: use word-boundary masking so
                # digit runs inside timestamps are not corrupted.
                if len(secret) <= 8 and secret.isdigit():
                    text = re.sub(
                        r"(?<!\d)" + re.escape(secret) + r"(?!\d)",
                        "*" * 6,
                        text,
                    )
                else:
                    text = text.replace(secret, "*" * 6)
        return text


redact = Redactor()


@dataclass
class CommandResult:
    returncode: int
    stdout: str
    stderr: str
    combined: str

    def to_dict(self):
        return {
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "combined": self.combined,
        }


@dataclass
class ActionLog:
    action: str
    timestamp: float
    result: Optional[CommandResult] = None


@dataclass
class ManagerStatus:
    state: State
    uptime: Optional[float]
    ttl_remaining: Optional[float]
    last_health_check: Optional[float]
    last_health_ok: bool
    consecutive_failures: int
    proxies_down: bool
    action_logs: dict[str, ActionLogDict]
    proxies: list[ProxyStatusDict]
    link_probes: list[LinkProbeDict]
    auto_restarts: int


async def _drain_stream(
    stream: Optional[asyncio.StreamReader], sink: Optional[Callable[[str], None]] = None
):
    """Keep reading a pipe so the writer never blocks on a full 64K buffer."""
    if stream is None:
        return
    try:
        async for raw in stream:
            if sink:
                sink(redact(raw.decode(errors="replace")))
    except asyncio.CancelledError:
        raise
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("drain ended: %s", e)


async def _run_command(
    command: str,
    timeout: int,
    extra_env: Optional[dict] = None,
    ready_match: Optional[str] = None,
    failure_match: Optional[str] = None,
    on_line: Optional[Callable[[str], None]] = None,
) -> tuple[CommandResult, Optional[asyncio.subprocess.Process]]:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)

    if timeout <= 0 and ready_match:
        # Long-running: stream stdout+stderr, return on match; process stays alive
        proc = await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
        )

        lines: list[str] = []

        async def read_until_match() -> str:
            assert proc.stdout is not None
            async for raw in proc.stdout:
                line = redact(raw.decode(errors="replace"))
                if not is_noise(line):
                    lines.append(line)
                    if on_line:
                        on_line(line)
                if ready_match in line:
                    return "ready"
                if failure_match and failure_match in line:
                    return "failure"
            return "eof"

        try:
            reason = await read_until_match()
        except asyncio.CancelledError:
            proc.kill()
            raise

        combined = "".join(lines)

        if reason == "ready":
            return CommandResult(0, combined, "", combined), proc

        if reason == "failure":
            # The client printed the failure marker but may keep running
            # (Forti uses timeout: -1) — kill it so it cannot linger, then
            # bound the reap; an untimed wait here hangs the start forever.
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            rc = await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            rc = 1
        return CommandResult(rc if rc is not None else 1, "", combined, combined), None

    # Short-lived: read both streams line-by-line until exit or timeout
    proc = await asyncio.create_subprocess_shell(
        command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )

    stdout_lines: list[str] = []
    stderr_lines: list[str] = []

    async def read_stream(stream: asyncio.StreamReader, dest: list[str], prefix: str = ""):
        async for raw in stream:
            line = redact(raw.decode(errors="replace"))
            if is_noise(line):
                continue
            dest.append(line)
            if on_line:
                on_line(prefix + line)

    try:
        _timeout = timeout if timeout > 0 else None
        await asyncio.wait_for(
            asyncio.gather(
                read_stream(proc.stdout, stdout_lines),
                read_stream(proc.stderr, stderr_lines, "[stderr] "),
            ),
            timeout=_timeout,
        )
        await proc.wait()
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        msg = f"[timeout after {timeout}s]"
        if on_line:
            on_line(msg + "\n")
        # Keep whatever was captured before the timeout — discarding it leaves
        # "[timeout after 120s]" as the only clue to why the command hung.
        stdout = "".join(stdout_lines)
        stderr = "".join(stderr_lines)
        combined = "\n".join(x for x in (stdout.strip(), stderr.strip(), msg) if x)
        return CommandResult(RC_TIMEOUT, stdout, stderr + msg, combined), None

    stdout = "".join(stdout_lines)
    stderr = "".join(stderr_lines)
    combined = stdout + ("\n--- stderr ---\n" + stderr if stderr else "")

    return CommandResult(
        returncode=proc.returncode,
        stdout=stdout,
        stderr=stderr,
        combined=combined.strip(),
    ), None


# ── proxy supervision ────────────────────────────────────────────────────────


class ProxyRunner:
    """A proxy daemon whose lifetime is bound to the VPN being RUNNING.

    Started fresh every time the tunnel comes up — never resumed. Dante binds
    its external interface at startup, so a redial that recreates the tunnel
    device requires a restart, not a reconnect.
    """

    def __init__(self, cfg: ProxyConfig, on_line: Optional[Callable[[str], None]] = None):
        self.cfg = cfg
        self.state = ProxyState.STOPPED
        self.last_error: Optional[str] = None
        self.started_at: Optional[float] = None
        self.restarts = 0
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._pgid: Optional[int] = None
        self._drain: Optional[asyncio.Task] = None
        self._watch: Optional[asyncio.Task] = None
        self._log: deque[str] = deque(maxlen=200)
        self._want_up = False
        self._detached = False
        self._on_line = on_line
        # Probing the port opens and drops a TCP connection, and doing that on
        # every UI poll is what starved Dante's negotiation children. Cache it.
        self._probe_at: float = 0.0
        self._probe_ok: bool = False

    # -- public -------------------------------------------------------------

    async def start(self) -> bool:
        self._want_up = True
        self.restarts = 0
        # Double-start is a real scenario (a pill restart racing the
        # health-recovery re-spawn) and _spawn overwrites _proc/_pgid:
        # spawning over a running daemon ORPHANS it beyond any tracking,
        # and the port outlives every later kill because the handle moved
        # to the new generation. Never re-spawn over a live group.
        if self.state in (ProxyState.RUNNING, ProxyState.STARTING) and self._group_alive():
            logger.info("proxy %s: start while already running — no-op", self.cfg.name)
            return True
        # BUG-17: a FAILED proxy whose daemon escaped every kill must not be
        # re-spawned over the old listener — _wait_ready probes the port and
        # declares the new generation RUNNING even though the port belongs to
        # the escaped daemon. Kill again and refuse if it still serves.
        if self.state == ProxyState.FAILED and await self._still_serving():
            logger.warning(
                "proxy %s: FAILED but still serving — killing before re-spawn",
                self.cfg.name,
            )
            await self._kill()
            if await self._still_serving():
                self.last_error = (
                    f"port {self.cfg.listen} still serving after kill — "
                    "refusing to spawn over escaped daemon"
                )
                logger.error("proxy %s: %s", self.cfg.name, self.last_error)
                return False
        return await self._spawn()

    async def stop(self):
        self._want_up = False
        if self._watch and not self._watch.done():
            self._watch.cancel()
        await self._kill()
        # Report the truth, not the wish: a proxy that outlived every kill
        # must not be shown as STOPPED (v0.9.4 field finding: orphaned
        # daemons served client traffic under a STOPPED label for an hour).
        if await self._still_serving():
            self.state = ProxyState.FAILED
        else:
            self.state = ProxyState.STOPPED
        self.started_at = None

    async def refresh_probe(self, max_age: float = 8.0) -> bool:
        """Is the port accepting connections? Cached, so many callers cost one probe."""
        now = time.monotonic()
        if now - self._probe_at < max_age:
            return self._probe_ok
        if self.cfg.listen:
            self._probe_ok = await self._probe_port()
        else:
            self._probe_ok = self._group_alive()
        self._probe_at = now
        return self._probe_ok

    async def restart(self) -> bool:
        """Stop and start again. The UI uses this as its proxy button."""
        logger.info("proxy %s: restart requested", self.cfg.name)
        await self.stop()
        self._probe_at = 0.0
        return await self.start()

    def status(self) -> ProxyStatusDict:
        return {
            "name": self.cfg.name,
            "state": self.state.value,
            "listening": self._probe_ok,
            "listen": self.cfg.listen,
            "uptime": round(time.time() - self.started_at, 1) if self.started_at else None,
            "restarts": self.restarts,
            "detached": self._detached,
            "last_error": self.last_error,
            "log": list(self._log)[-20:],
        }

    async def is_listening(self) -> bool:
        if self.state != ProxyState.RUNNING:
            return False
        if not self.cfg.listen:
            return True
        return await self._probe_port()

    # -- internals ----------------------------------------------------------

    def _emit(self, line: str):
        self._log.append(line.rstrip("\n"))
        if self._on_line:
            self._on_line(f"[{self.cfg.name}] {line}")

    async def _spawn(self) -> bool:
        self.state = ProxyState.STARTING
        self.last_error = None
        logger.info("proxy %s: starting", self.cfg.name)
        try:
            # start_new_session: danted and tinyproxy both fork worker children
            # and re-parent away from us, so signalling the direct child is not
            # enough — we need a process group of our own to signal.
            proc = await asyncio.create_subprocess_shell(
                self.cfg.command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        except Exception as e:
            self.last_error = f"spawn failed: {e}"
            self.state = ProxyState.FAILED
            self._emit(self.last_error + "\n")
            return False

        self._proc = proc
        self._detached = False
        try:
            self._pgid = os.getpgid(proc.pid)
        except ProcessLookupError:
            self._pgid = proc.pid
        self._drain = asyncio.create_task(_drain_stream(proc.stdout, self._emit))

        if await self._wait_ready(proc):
            self.state = ProxyState.RUNNING
            self.started_at = time.time()
            self._watch = asyncio.create_task(self._watch_exit(proc))
            logger.info("proxy %s: running", self.cfg.name)
            return True

        await self._kill()
        self.state = ProxyState.FAILED
        logger.warning("proxy %s: failed — %s", self.cfg.name, self.last_error)
        return False

    async def _probe_port(self) -> bool:
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(self.cfg.listen_host, self.cfg.listen),
                timeout=2,
            )
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return True
        except (OSError, asyncio.TimeoutError):
            return False

    def _group_alive(self) -> bool:
        if self._pgid is None:
            return False
        try:
            os.killpg(self._pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    async def _still_serving(self) -> bool:
        if self.cfg.listen and await self._probe_port():
            return True
        return self._group_alive()

    async def _wait_ready(self, proc: asyncio.subprocess.Process) -> bool:
        if not self.cfg.listen:
            await asyncio.sleep(0.5)
            if proc.returncode is not None:
                self.last_error = f"exited immediately rc={proc.returncode}"
                return False
            return True

        deadline = time.monotonic() + self.cfg.ready_timeout
        while time.monotonic() < deadline:
            if proc.returncode is not None:
                self.last_error = f"exited rc={proc.returncode} before listening"
                return False
            if await self._probe_port():
                return True
            await asyncio.sleep(0.25)
        self.last_error = (
            f"port {self.cfg.listen} not listening after {self.cfg.ready_timeout:.0f}s"
        )
        return False

    async def _watch_exit(self, proc: asyncio.subprocess.Process):
        try:
            rc = await proc.wait()
        except asyncio.CancelledError:
            return
        if not self._want_up:
            return

        # A daemon that forks and detaches makes our direct child exit while the
        # service keeps listening. That is not a crash — keep supervising it.
        #
        # Supervise by process group, NOT by probing the port. Probing opens and
        # drops a TCP connection on every check, and dante logs each one as
        # "eof from local client"; at a 2s interval that churn starved its
        # negotiation children and real clients timed out without ever reaching
        # the log. Signal 0 to the process group costs nothing and touches no
        # socket.
        if self.cfg.listen and await self._probe_port():
            self._detached = True
            logger.info(
                "proxy %s: detached from its launcher, supervising by process group",
                self.cfg.name,
            )
            while self._want_up and self._group_alive():
                await asyncio.sleep(5)
            if not self._want_up:
                return
            self.last_error = "process group exited"
        else:
            self.last_error = f"exited unexpectedly rc={rc}"
        self._emit(self.last_error + "\n")
        logger.warning("proxy %s: %s", self.cfg.name, self.last_error)
        if self.restarts >= self.cfg.max_restarts:
            self.state = ProxyState.FAILED
            return
        self.restarts += 1
        await asyncio.sleep(self.cfg.restart_backoff * self.restarts)
        if self._want_up:
            await self._spawn()

    async def _kill(self):
        proc = self._proc
        pgid = self._pgid

        self._signal_group(pgid, signal.SIGTERM)
        if proc is not None and proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass

        # The direct child exiting proves nothing when the daemon has detached:
        # wait for the port to go quiet, then take the whole group down hard.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and await self._still_serving():
            await asyncio.sleep(0.25)
        if await self._still_serving():
            logger.warning("proxy %s: still serving after SIGTERM — SIGKILL group", self.cfg.name)
            self._signal_group(pgid, signal.SIGKILL)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and await self._still_serving():
                await asyncio.sleep(0.25)

        if await self._still_serving():
            # The group kill missed: a handle from a racing re-spawn, or a
            # daemon that re-parented out of our session (dante does both).
            # This container is single-purpose, so a name sweep can hit only
            # this proxy and its supervisor wrapper.
            logger.warning("proxy %s: group kill missed — sweeping by process name", self.cfg.name)
            await self._pkill_daemon()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and await self._still_serving():
                await asyncio.sleep(0.25)

        if await self._still_serving():
            self.last_error = (
                f"port {self.cfg.listen} still serving after "
                "SIGKILL sweep — proxy escaped supervision"
            )
            logger.error("proxy %s: %s", self.cfg.name, self.last_error)

        if self._drain and not self._drain.done():
            self._drain.cancel()
        self._proc = None
        self._pgid = None
        self._detached = False

    @staticmethod
    def _signal_group(pgid: Optional[int], sig: int):
        if pgid is None:
            return
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    def _daemon_word(self) -> str:
        """The actual daemon binary from the launch command:
        /opt/vpn/proxy-run.sh <name> <daemon> [args…] → <daemon>."""
        parts = shlex.split(self.cfg.command)
        if len(parts) >= 3 and parts[0].endswith("proxy-run.sh"):
            return parts[2]
        return parts[0] if parts else ""

    async def _pkill_daemon(self):
        daemon = self._daemon_word()
        if not daemon:
            return
        for args in (
            ("-KILL", "-x", daemon),
            ("-KILL", "-f", f"proxy-run.sh {self.cfg.name}"),
        ):
            proc = await asyncio.create_subprocess_exec(
                "pkill",
                *args,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await proc.wait()


class ProxyGroup:
    def __init__(self, cfgs: list[ProxyConfig], on_line: Optional[Callable[[str], None]] = None):
        self.runners = [ProxyRunner(c, on_line) for c in cfgs]

    async def start_all(self) -> list[str]:
        failed = []
        for r in self.runners:
            if not await r.start():
                failed.append(f"{r.cfg.name}: {r.last_error}")
        return failed

    async def stop_all(self):
        for r in self.runners:
            await r.stop()

    def status(self) -> list[ProxyStatusDict]:
        return [r.status() for r in self.runners]

    def get(self, name: str) -> Optional[ProxyRunner]:
        for r in self.runners:
            if r.cfg.name == name:
                return r
        return None

    def names(self) -> list[str]:
        return [r.cfg.name for r in self.runners]

    async def refresh_probes(self) -> None:
        for r in self.runners:
            await r.refresh_probe()

    async def all_listening(self) -> bool:
        for r in self.runners:
            if not await r.is_listening():
                return False
        return True


# ── manager ──────────────────────────────────────────────────────────────────


class ProcManager:
    # Module-level weakref registry so a crash-leak cleanup can find live
    # instances (Part 3: harness leak fix).  WeakSet ensures the registry
    # does not prevent garbage-collection of managers that the user dropped.
    _instances: WeakSet["ProcManager"] = WeakSet()

    def __init__(self, cfg: AppConfig):
        ProcManager._instances.add(self)
        self.cfg: ProcConfig = cfg.proc
        self._state = State.STOPPED
        self._started_at: Optional[float] = None
        self._last_health_check: Optional[float] = None
        self._last_health_ok: bool = False
        self._consecutive_failures: int = 0
        self._health_task: Optional[asyncio.Task] = None
        self._action_logs: dict[str, ActionLog] = {}
        # Guards start/stop state transitions (RESETTING, STARTING, STOPPING,
        # etc.).  Snapshot reads elsewhere (status(), gateway_blocked()) are
        # deliberately lock-free — single event loop, tolerant reads.
        self._lock = asyncio.Lock()
        self._running_proc: Optional[asyncio.subprocess.Process] = None
        self._proc_drain: Optional[asyncio.Task] = None
        self._proc_tail: deque[str] = deque(maxlen=500)
        self._link_probes: list[LinkProbeDict] = []
        self._auto_restarts = 0
        self._auto_task: Optional[asyncio.Task] = None
        self._ttl_task: Optional[asyncio.Task] = None
        # When the 2-miss proxy-stop fired and proxies haven't recovered.
        self._proxies_down: bool = False
        # Gateway contact budget — enforced state, because the corporate
        # gateway rate-limits dial attempts and a restart must not wipe the
        # cooldown. None when GATEWAY_STATE_FILE is unset (forti, stubs).
        self.gateway: Optional[GatewayBudget] = (
            GatewayBudget.from_env() if GatewayBudget.enabled() else None
        )
        # Live output streaming — bounded so a long/flapping session cannot
        # grow it without limit (BUG-07). _live_seq counts appended lines
        # absolutely, so stream_live_output can skip dropped-front lines.
        self._live_lines: deque[str] = deque(maxlen=_LIVE_MAX_LINES)
        self._live_seq: int = 0
        self._live_done: bool = True
        # Proxy output goes only to each runner's bounded log (the UI proxy
        # accordion), NOT into the start live stream: dante logs every
        # connection, so feeding it here grew _live_lines for the whole
        # RUNNING lifetime (BUG-07).
        self.proxies = ProxyGroup(cfg.proxies)
        # Register configurable secret env-var names so their values are
        # also redacted from command output (SEC-06).
        redact.register_env_names([cfg.proc.start.arg_env, cfg.proc.start.totp_secret_env])

    # ── live output ──────────────────────────────────────────────────────────

    def _live_reset(self):
        self._live_lines = deque(maxlen=_LIVE_MAX_LINES)
        self._live_seq = 0
        self._live_done = False

    def _live_append(self, line: str):
        self._live_lines.append(line)
        self._live_seq += 1

    def _live_finish(self):
        self._live_done = True

    async def stream_live_output(self):
        """Async generator — yields lines as they're produced by the running command.

        The buffer is a bounded deque; ``idx`` is an absolute sequence number,
        so a consumer that falls behind skips dropped-front lines instead of
        indexing out of range. Terminates once ``_live_done`` and all lines are
        drained (main.py then emits the ``[DONE]`` sentinel).
        """
        idx = 0
        while True:
            base = self._live_seq - len(self._live_lines)
            if idx < base:
                idx = base
            if idx < self._live_seq:
                yield self._live_lines[idx - base]
                idx += 1
            elif self._live_done:
                break
            else:
                await asyncio.sleep(0.05)

    def output_tail(self) -> list[str]:
        return list(self._proc_tail)

    # ── public API ──────────────────────────────────────────────────────────

    async def start(self, arg: Optional[str] = None) -> CommandResult:
        async with self._lock:
            if self._state in (
                State.RUNNING,
                State.STARTING,
                State.RESETTING,
                State.LINKING,
                State.STOPPING,
            ):
                if self._state == State.STOPPING:
                    return CommandResult(0, "", "stop in progress", "stop in progress")
                return CommandResult(0, "", "already running", "already running")
            # CFG-07: enforce arg_required before budget or state churn.
            # Pure check — no TOTP generation, no gateway budget, no state.
            if self.cfg.start.arg_required and not arg and not self.cfg.start.totp_secret_env:
                return CommandResult(2, "", "argument required (OTP)", "argument required (OTP)")
            # Budget before state: a blocked dial must not churn RESETTING and
            # must not consume the attempt the cooldown is protecting.
            blocked = self._gateway_block(arg)
            if blocked is not None:
                return blocked
            # claim the state inside the lock so a second /start can't race in
            self._set_state(State.RESETTING)

        self._live_reset()
        try:
            return await self._start_sequence(arg)
        finally:
            self._live_finish()

    async def _abort_if_stopping(
        self, prior: Optional[CommandResult] = None
    ) -> Optional[CommandResult]:
        """Phase-boundary guard (FEA-12 race finding): once a concurrent stop()
        sets STOPPING it owns the state machine — the start sequence must not
        force RUNNING/FAILED over it. Returns an abort result (and cleans up a
        dial/proxies that landed after stop's teardown) when stopping, else None.
        """
        if self._state not in (State.STOPPING, State.STOPPED):
            return None
        await self._kill_running_proc()
        await self.proxies.stop_all()
        transcript = prior.combined if prior else ""
        abort = CommandResult(
            1,
            "",
            "start aborted: stop requested",
            (transcript + "\n[start] aborted — stop requested").strip(),
        )
        self._log_action("start", abort)
        self._live_append("[start] aborted — stop requested\n")
        return abort

    async def _start_sequence(self, arg: Optional[str]) -> CommandResult:
        # 1. proxies must never outlive a tunnel
        await self.proxies.stop_all()

        # 2. clean slate — idempotent teardown of any previous tunnel
        if self.cfg.reset:
            self._set_state(State.RESETTING)
            self._live_append("[reset] restoring link to a clean state\n")
            reset_result, _ = await _run_command(
                self.cfg.reset.command,
                self.cfg.reset.timeout,
                on_line=self._live_append,
            )
            self._log_action("reset", reset_result)
            if reset_result.returncode != 0:
                self._live_append(
                    f"[reset] warning: exited rc={reset_result.returncode}, continuing\n"
                )

        # 3. dial
        abort = await self._abort_if_stopping()
        if abort:
            return abort
        self._set_state(State.STARTING)
        resolved = self._resolve_arg(arg)
        redact.add(resolved)
        extra_env = {}
        if resolved and self.cfg.start.arg_env:
            extra_env[self.cfg.start.arg_env] = resolved

        if self.gateway:
            self.gateway.note_dial_started()
            if arg:
                self.gateway.note_arg(arg)

        result, live_proc = await _run_command(
            self.cfg.start.command,
            self.cfg.start.timeout,
            extra_env=extra_env or None,
            ready_match=self.cfg.start.ready_match,
            failure_match=self.cfg.start.failure_match,
            on_line=self._live_append,
        )
        self._log_action("start", result)

        dialed = False
        if live_proc is not None:
            # Long-running client: keep draining its pipe or it blocks at 64K and
            # the tunnel silently freezes.
            self._running_proc = live_proc
            self._proc_drain = asyncio.create_task(
                _drain_stream(live_proc.stdout, self._proc_tail.append)
            )
            dialed = True
        elif result.returncode == 0:
            if self.cfg.start.ready_match:
                dialed = self.cfg.start.ready_match in result.combined
            else:
                dialed = True

        if not dialed:
            self._record_dial_failure(result)
            abort = await self._abort_if_stopping(result)
            if abort:
                return abort
            await self._teardown_after_failure()
            async with self._lock:
                self._set_state(State.FAILED)
            return result

        # 4. wire the tunnel's DNS into dnsmasq, THEN verify the tunnel is
        #    usable. Order matters: one readiness probe resolves the internal
        #    name THROUGH dnsmasq, and dnsmasq only learns the corporate
        #    zone after the overlay is applied — validating before wiring is
        #    a guaranteed deadlock that tears down a healthy tunnel. The
        #    hook is idempotent (write servers-file + SIGHUP); the health
        #    loop re-runs it when health turns OK again.
        abort = await self._abort_if_stopping(result)
        if abort:
            return abort
        await self._on_healthy_hook()

        self._set_state(State.LINKING)
        if not await self._await_link_ready():
            abort = await self._abort_if_stopping(result)
            if abort:
                return abort
            self._live_append("[link] probes did not pass — tunnel is not usable\n")
            self._record_failure_class(CLASS_LINK)
            await self._teardown_after_failure()
            async with self._lock:
                self._set_state(State.FAILED)
            # Overwrite the dial's rc-0 log so the UI's rc matches the FAILED
            # badge; keep the dial transcript for diagnosis.
            link_result = CommandResult(
                1,
                result.stdout,
                "link probes failed",
                result.combined + "\n[link] probes failed",
            )
            self._log_action("start", link_result)
            return link_result

        # 5. bring the proxies up. DNS and proxies are driven by health
        #    from here on, not by the connect script.
        abort = await self._abort_if_stopping(result)
        if abort:
            return abort
        failures = await self.proxies.start_all()
        if failures:
            msg = "; ".join(failures)
            self._live_append(f"[proxy] failed to start: {msg}\n")
            logger.error("proxy start failed: %s", msg)

        abort = await self._abort_if_stopping(result)
        if abort:
            return abort
        async with self._lock:
            self._last_health_ok = True
            self._mark_running()
        if self.gateway:
            self.gateway.note_success()
        self._live_append("[ok] tunnel up, proxies up\n")
        return result

    async def stop(self) -> CommandResult:
        async with self._lock:
            if self._state == State.STOPPED:
                return CommandResult(0, "", "already stopped", "already stopped")
            self._set_state(State.STOPPING)
            self._cancel_health_task()
            self._cancel_auto_restart()
            self._proxies_down = False

        result = await self._teardown(log=True, zero_counters=True)

        async with self._lock:
            self._set_state(State.STOPPED)

        return result

    async def restart(self, arg: Optional[str] = None) -> CommandResult:
        await self.stop()
        return await self.start(arg)

    def status(self) -> ManagerStatus:
        uptime = None
        ttl_remaining = None
        if self._started_at and self._state in (State.RUNNING, State.DEGRADED):
            uptime = time.time() - self._started_at
            if self.cfg.health.session_ttl > 0:
                ttl_remaining = max(0.0, self.cfg.health.session_ttl - uptime)

        return ManagerStatus(
            state=self._state,
            uptime=uptime,
            ttl_remaining=ttl_remaining,
            last_health_check=self._last_health_check,
            last_health_ok=self._last_health_ok,
            consecutive_failures=self._consecutive_failures,
            proxies_down=self._proxies_down,
            action_logs={
                k: {
                    "action": v.action,
                    "timestamp": v.timestamp,
                    "result": v.result.to_dict() if v.result else None,
                }
                for k, v in self._action_logs.items()
            },
            proxies=self.proxies.status(),
            link_probes=list(self._link_probes),
            auto_restarts=self._auto_restarts,
        )

    async def proxies_healthy(self) -> bool:
        return await self.proxies.all_listening()

    # ── gateway budget ──────────────────────────────────────────────────────

    # Usage errors (operator typos) are exempt from cooldown via the generic
    # `[usage]` marker → CLASS_USAGE in the gateway classifier — charging
    # cooldown for them would punish the operator, not the gateway.

    def gateway_blocked(self) -> float:
        """Seconds until a dial is allowed; 0 when unbounded/no governor."""
        return self.gateway.blocked_seconds() if self.gateway else 0.0

    def _gateway_block(self, arg: Optional[str]) -> Optional[CommandResult]:
        if not self.gateway:
            return None
        rem = self.gateway.blocked_seconds()
        if rem > 0:
            msg = (
                f"gateway cooldown: next dial in {rem:.0f}s "
                f"(last failure: {self.gateway.last_class or 'spacing'}) — "
                "the corporate gateway rate-limits dial attempts; "
                "wait it out, see GET /status -> gateway"
            )
            return CommandResult(RC_GATEWAY_COOLDOWN, "", msg, msg)
        if arg and self.gateway.arg_reused(arg):
            msg = (
                "that code was already submitted on the previous attempt — "
                "OTP codes are single-use; a stale code becomes an "
                "authentication failure at the gateway and feeds account "
                "lockout. Wait for the next code."
            )
            return CommandResult(RC_OTP_REUSED, "", msg, msg)
        return None

    def _record_dial_failure(self, result: CommandResult):
        if not self.gateway:
            return
        text = result.combined or ""
        klass = classify_start_output(text)
        if klass == CLASS_USAGE:
            return
        self._record_failure_class(klass)

    def _record_failure_class(self, klass: str):
        if not self.gateway:
            return
        self.gateway.note_failure(klass)
        rem = self.gateway.blocked_seconds()
        extra = (
            " — next start restarts the daemon locally first" if self.gateway.daemon_suspect else ""
        )
        self._live_append(f"[gateway] dial failed ({klass}); next dial in {rem:.0f}s{extra}\n")

    # ── internals ───────────────────────────────────────────────────────────

    def _resolve_arg(self, arg: Optional[str]) -> Optional[str]:
        if arg:
            return arg
        env_name = self.cfg.start.totp_secret_env
        secret = os.environ.get(env_name or "", "").replace(" ", "")
        if not secret:
            return None
        import pyotp

        try:
            code = pyotp.TOTP(secret).now()
        except Exception as e:
            logger.error("TOTP generation failed: %s", e)
            return None
        logger.info("generated TOTP code from %s", env_name)
        return code

    def _can_auto_start(self) -> bool:
        """Unattended re-dial is only possible when no human-supplied arg is needed."""
        if not self.cfg.start.arg_env:
            return True
        env_name = self.cfg.start.totp_secret_env
        return bool(env_name and os.environ.get(env_name))

    async def _await_link_ready(self) -> bool:
        probes = list(self.cfg.link.ready_probes)
        # BUG-25: unrun probes carry ok=None so /status can tell "not run"
        # (gate broke on an earlier probe) apart from "ran and failed".
        self._link_probes = [{"command": p, "ok": None, "output": None} for p in probes]
        if not probes:
            return True

        deadline = time.monotonic() + self.cfg.link.timeout
        while time.monotonic() < deadline:
            all_ok = True
            for entry in self._link_probes:
                # Check the deadline BEFORE each probe so a slow probe
                # cannot overrun link.timeout by more than one probe_timeout.
                # A deadline stop is NOT a pass: unrun probes must not let
                # the gate report success (all_ok starts True each round).
                if time.monotonic() >= deadline:
                    all_ok = False
                    break
                res, _ = await _run_command(entry["command"], timeout=self.cfg.link.probe_timeout)
                entry["ok"] = res.returncode == 0
                entry["output"] = res.combined[-200:] if res.combined else ""
                if not entry["ok"]:
                    all_ok = False
                    self._live_append(f"[link] waiting: {entry['command']}\n")
                    break
                self._live_append(f"[link] ok: {entry['command']}\n")
            if all_ok:
                return True
            await asyncio.sleep(self.cfg.link.probe_interval)

        return all(e["ok"] for e in self._link_probes)

    async def _teardown(
        self, *, reset: bool = False, log: bool = True, zero_counters: bool = False
    ) -> CommandResult:
        """Unified teardown: stop proxies, run stop/reset command, log, kill,
        clear _started_at, and optionally zero failure counters.

        Callers keep their own state transitions and lock boundaries.
        """
        await self.proxies.stop_all()

        if reset and self.cfg.reset:
            result, _ = await _run_command(self.cfg.reset.command, self.cfg.reset.timeout)
            action_name = "reset"
        else:
            result, _ = await _run_command(self.cfg.stop.command, self.cfg.stop.timeout)
            action_name = "stop"

        if log:
            self._log_action(action_name, result)

        await self._kill_running_proc()
        self._started_at = None
        if zero_counters:
            self._consecutive_failures = 0
            self._auto_restarts = 0

        return result

    async def _teardown_after_failure(self):
        await self._teardown(log=True)

    async def _kill_running_proc(self):
        if self._proc_drain and not self._proc_drain.done():
            self._proc_drain.cancel()
        self._proc_drain = None
        if self._running_proc is not None:
            try:
                self._running_proc.kill()
            except ProcessLookupError:
                pass
            self._running_proc = None

    def _set_state(self, state: State):
        if state != self._state:
            logger.info("state: %s → %s", self._state, state)
        self._state = state

    def _mark_running(self):
        self._set_state(State.RUNNING)
        self._started_at = time.time()
        self._consecutive_failures = 0
        self._auto_restarts = 0
        self._proxies_down = False
        self._cancel_health_task()
        self._health_task = asyncio.create_task(self._health_loop())

    def _cancel_health_task(self):
        if self._health_task and not self._health_task.done():
            self._health_task.cancel()

    def _cancel_auto_restart(self):
        if self._auto_task and not self._auto_task.done():
            self._auto_task.cancel()
        self._auto_task = None

    def _clear_ttl_task(self, _task: asyncio.Task) -> None:
        self._ttl_task = None

    async def shutdown(self) -> None:
        """Idempotent shutdown: cancel background tasks, stop proxies, kill
        the running VPN client, and set STOPPED.  Does NOT run the stop
        command — the Docker 10 s grace is preserved; killing locally is the
        deterministic path."""
        if self._state == State.STOPPED:
            return
        self._cancel_health_task()
        self._cancel_auto_restart()
        self._proxies_down = False
        if self._ttl_task and not self._ttl_task.done():
            self._ttl_task.cancel()
        await self.proxies.stop_all()
        await self._kill_running_proc()
        self._set_state(State.STOPPED)

    def _log_action(self, action: str, result: CommandResult):
        self._action_logs[action] = ActionLog(action=action, timestamp=time.time(), result=result)

    async def _on_healthy_hook(self):
        """Runs pre-link after a successful dial and on health recovery.
        Reloads dnsmasq so the resolvers follow the tunnel rather than the
        connect script's timing."""
        cmd = self.cfg.health.on_healthy
        if not cmd:
            return
        result, _ = await _run_command(cmd, timeout=20, on_line=self._live_append)
        self._log_action("on_healthy", result)
        if result.returncode != 0:
            logger.warning("on_healthy hook failed rc=%d", result.returncode)

    async def _enter_degraded(self, reason: str):
        """Tunnel is unusable — tear the proxies down before anything can use them."""
        logger.warning("degraded: %s", reason)
        self._set_state(State.DEGRADED)

        action = self.cfg.health.on_degraded
        if action == "stop":
            await self._teardown(reset=False)
        elif action == "reset" and self.cfg.reset:
            await self._teardown(reset=True)
        else:
            await self.proxies.stop_all()

        self._schedule_auto_restart()

    def _schedule_auto_restart(self):
        cfg = self.cfg.health
        if not cfg.auto_restart:
            return
        if not self._can_auto_start():
            logger.info(
                "auto_restart enabled but re-dial needs an interactive arg — "
                "waiting for POST /start"
            )
            return
        if cfg.max_auto_restarts and self._auto_restarts >= cfg.max_auto_restarts:
            logger.warning("auto-restart budget exhausted (%d)", self._auto_restarts)
            return

        self._auto_restarts += 1
        delay = cfg.auto_restart_backoff * self._auto_restarts

        async def _redial():
            logger.info("auto-restart #%d in %ds", self._auto_restarts, delay)
            await asyncio.sleep(delay)
            if self._state != State.DEGRADED:
                return
            async with self._lock:
                self._set_state(State.STOPPED)
            await self.start()

        self._cancel_auto_restart()
        self._auto_task = asyncio.create_task(_redial())

    async def _health_loop(self):
        cfg = self.cfg.health
        try:
            while True:
                await asyncio.sleep(cfg.interval)

                if self._running_proc is not None and self._running_proc.returncode is not None:
                    rc = self._running_proc.returncode
                    async with self._lock:
                        await self._kill_running_proc()
                    await self._enter_degraded(f"VPN client exited rc={rc}")
                    return

                if cfg.session_ttl > 0 and self._started_at:
                    if time.time() - self._started_at >= cfg.session_ttl:
                        logger.info("session TTL expired, stopping")
                        # Hold a strong reference: the loop only keeps weak
                        # refs, so an unreferenced task can be GC'd mid-run.
                        self._ttl_task = asyncio.create_task(self.stop())
                        self._ttl_task.add_done_callback(self._clear_ttl_task)
                        return

                result, _ = await _run_command(cfg.command, timeout=max(cfg.interval - 1, 5))
                self._last_health_check = time.time()
                self._log_action("health", result)

                ok = result.returncode == cfg.success_exit_code
                if cfg.failure_string and cfg.failure_string in result.combined:
                    ok = False
                if cfg.success_string and cfg.success_string not in result.combined:
                    ok = False

                if ok:
                    recovered = not self._last_health_ok
                    async with self._lock:
                        self._last_health_ok = True
                        self._consecutive_failures = 0
                        self._proxies_down = False
                    if recovered:
                        # Health came back: reload DNS, then bring the proxies
                        # up again. They were stopped on the second consecutive miss.
                        logger.info("health recovered — reloading DNS and restarting proxies")
                        self._live_append(
                            "[health] recovered — reloading DNS, restarting proxies\n"
                        )
                        await self._on_healthy_hook()
                        await self.proxies.start_all()
                    continue

                async with self._lock:
                    self._last_health_ok = False
                    self._consecutive_failures += 1
                if self._consecutive_failures == 2:
                    # Proxies go down on the SECOND consecutive miss, not the
                    # first. Measured live 2026-11-19: single misses happen on
                    # a BUSY-but-healthy tunnel — UDP DNS queues behind rx
                    # bursts (100 KB–3.4 MB per 5 s) and blows the probe
                    # timeout while the data plane is fine. 3/3 remains the
                    # real tunnel-loss degrade with full teardown.
                    logger.info("health failing twice — stopping proxies until it recovers")
                    self._proxies_down = True
                    self._live_append("[health] failing — proxies stopped until it recovers\n")
                    await self.proxies.stop_all()
                logger.warning(
                    "health fail %d/%d",
                    self._consecutive_failures,
                    cfg.consecutive_failures,
                )
                if self._consecutive_failures >= cfg.consecutive_failures:
                    await self._enter_degraded(
                        f"{self._consecutive_failures} consecutive health failures"
                    )
                    return

        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error("health loop error: %s", e)
