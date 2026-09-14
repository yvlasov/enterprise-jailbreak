from __future__ import annotations
import asyncio
import logging
import os
import signal
import time
import re
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Iterable, Optional

from config import AppConfig, ProcConfig, ProxyConfig

logger = logging.getLogger("procwatch.manager")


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


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

# Lines the web UI does not need. The VPN client's own debug tracing and its
# repeated certificate warning drown out the few lines that matter.
_NOISE_RE = re.compile(
    r"(\bDEBUG\b|\bTRACE\b|Disabling all certificate checks)"
)


def is_noise(line: str) -> bool:
    return bool(_NOISE_RE.search(line))


def strip_ansi(text: str) -> str:
    """Colour codes from snx-rs/openfortivpn render as garbage in the web UI."""
    return _ANSI_RE.sub("", text)


class Redactor:
    """Masks credentials that leak into command output (pty echo, verbose clients)."""

    def __init__(self):
        self._extra: set[str] = set()

    def add(self, secret: Optional[str]):
        if secret and len(secret) >= 4:
            self._extra.add(secret)

    def _secrets(self) -> Iterable[str]:
        for var in _SECRET_ENV_VARS:
            val = os.environ.get(var)
            if val and len(val) >= 4:
                yield val
        yield from self._extra

    def __call__(self, text: str) -> str:
        if not text:
            return text
        text = strip_ansi(text)
        for secret in self._secrets():
            if secret in text:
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
    action_logs: dict
    proxies: list[dict]
    link_probes: list[dict]
    auto_restarts: int


async def _drain_stream(stream: Optional[asyncio.StreamReader],
                        sink: Optional[Callable[[str], None]] = None):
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

        rc = proc.returncode if proc.returncode is not None else await proc.wait()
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
        return CommandResult(-1, stdout, stderr + msg, combined), None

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

    # -- public -------------------------------------------------------------

    async def start(self) -> bool:
        self._want_up = True
        self.restarts = 0
        return await self._spawn()

    async def stop(self):
        self._want_up = False
        if self._watch and not self._watch.done():
            self._watch.cancel()
        await self._kill()
        self.state = ProxyState.STOPPED
        self.started_at = None

    def status(self) -> dict:
        return {
            "name": self.cfg.name,
            "state": self.state.value,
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
                asyncio.open_connection(self.cfg.listen_host, self.cfg.listen), timeout=2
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

    async def _wait_ready(self, proc) -> bool:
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
        self.last_error = f"port {self.cfg.listen} not listening after {self.cfg.ready_timeout:.0f}s"
        return False

    async def _watch_exit(self, proc):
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
            logger.info("proxy %s: detached from its launcher, supervising by process group",
                        self.cfg.name)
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
            logger.warning("proxy %s: still serving after SIGTERM — SIGKILL group",
                           self.cfg.name)
            self._signal_group(pgid, signal.SIGKILL)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and await self._still_serving():
                await asyncio.sleep(0.25)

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

    def status(self) -> list[dict]:
        return [r.status() for r in self.runners]

    async def all_listening(self) -> bool:
        for r in self.runners:
            if not await r.is_listening():
                return False
        return True


# ── manager ──────────────────────────────────────────────────────────────────

class ProcManager:
    def __init__(self, cfg: AppConfig):
        self.cfg: ProcConfig = cfg.proc
        self._state = State.STOPPED
        self._started_at: Optional[float] = None
        self._last_health_check: Optional[float] = None
        self._last_health_ok: bool = False
        self._consecutive_failures: int = 0
        self._health_task: Optional[asyncio.Task] = None
        self._action_logs: dict[str, ActionLog] = {}
        self._lock = asyncio.Lock()
        self._running_proc: Optional[asyncio.subprocess.Process] = None
        self._proc_drain: Optional[asyncio.Task] = None
        self._proc_tail: deque[str] = deque(maxlen=500)
        self._link_probes: list[dict] = []
        self._auto_restarts = 0
        self._auto_task: Optional[asyncio.Task] = None
        # Live output streaming
        self._live_lines: list[str] = []
        self._live_done: bool = True
        self.proxies = ProxyGroup(cfg.proxies, self._live_append)

    # ── live output ──────────────────────────────────────────────────────────

    def _live_reset(self):
        self._live_lines = []
        self._live_done = False

    def _live_append(self, line: str):
        self._live_lines.append(line)

    def _live_finish(self):
        self._live_done = True

    async def stream_live_output(self):
        """Async generator — yields lines as they're produced by the running command."""
        idx = 0
        while True:
            while idx < len(self._live_lines):
                yield self._live_lines[idx]
                idx += 1
            if self._live_done and idx >= len(self._live_lines):
                break
            await asyncio.sleep(0.05)
        # Drain any final lines added after done flag
        while idx < len(self._live_lines):
            yield self._live_lines[idx]
            idx += 1

    def output_tail(self) -> list[str]:
        return list(self._proc_tail)

    # ── public API ──────────────────────────────────────────────────────────

    async def start(self, arg: Optional[str] = None) -> CommandResult:
        async with self._lock:
            if self._state in (State.RUNNING, State.STARTING, State.RESETTING, State.LINKING):
                return CommandResult(0, "", "already running", "already running")
            # claim the state inside the lock so a second /start can't race in
            self._set_state(State.RESETTING)

        self._live_reset()
        try:
            return await self._start_sequence(arg)
        finally:
            self._live_finish()

    async def _start_sequence(self, arg: Optional[str]) -> CommandResult:
        # 1. proxies must never outlive a tunnel
        await self.proxies.stop_all()

        # 2. clean slate — idempotent teardown of any previous tunnel
        if self.cfg.reset:
            self._set_state(State.RESETTING)
            self._live_append("[reset] restoring link to a clean state\n")
            reset_result, _ = await _run_command(
                self.cfg.reset.command, self.cfg.reset.timeout, on_line=self._live_append
            )
            self._log_action("reset", reset_result)
            if reset_result.returncode != 0:
                self._live_append(
                    f"[reset] warning: exited rc={reset_result.returncode}, continuing\n"
                )

        # 3. dial
        self._set_state(State.STARTING)
        resolved = self._resolve_arg(arg)
        redact.add(resolved)
        extra_env = {}
        if resolved and self.cfg.start.arg_env:
            extra_env[self.cfg.start.arg_env] = resolved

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
            async with self._lock:
                self._set_state(State.FAILED)
            return result

        # 4. wait for the tunnel to become usable, not merely present
        self._set_state(State.LINKING)
        if not await self._await_link_ready():
            self._live_append("[link] probes did not pass — tunnel is not usable\n")
            await self._teardown_after_failure()
            async with self._lock:
                self._set_state(State.FAILED)
            return CommandResult(1, result.stdout, "link probes failed",
                                 result.combined + "\n[link] probes failed")

        # 5. only now may the proxies exist
        failures = await self.proxies.start_all()
        if failures:
            msg = "; ".join(failures)
            self._live_append(f"[proxy] failed to start: {msg}\n")
            logger.error("proxy start failed: %s", msg)

        async with self._lock:
            self._mark_running()
        self._live_append("[ok] tunnel up, proxies up\n")
        return result

    async def stop(self) -> CommandResult:
        async with self._lock:
            if self._state == State.STOPPED:
                return CommandResult(0, "", "already stopped", "already stopped")
            self._set_state(State.STOPPING)
            self._cancel_health_task()
            self._cancel_auto_restart()

        await self.proxies.stop_all()
        result, _ = await _run_command(self.cfg.stop.command, self.cfg.stop.timeout)
        self._log_action("stop", result)

        async with self._lock:
            await self._kill_running_proc()
            self._set_state(State.STOPPED)
            self._started_at = None
            self._consecutive_failures = 0
            self._auto_restarts = 0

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
            action_logs={k: {"action": v.action, "timestamp": v.timestamp,
                              "result": v.result.to_dict() if v.result else None}
                         for k, v in self._action_logs.items()},
            proxies=self.proxies.status(),
            link_probes=list(self._link_probes),
            auto_restarts=self._auto_restarts,
        )

    async def proxies_healthy(self) -> bool:
        return await self.proxies.all_listening()

    # ── internals ───────────────────────────────────────────────────────────

    def _resolve_arg(self, arg: Optional[str]) -> Optional[str]:
        if arg:
            return arg
        env_name = self.cfg.start.totp_secret_env
        secret = os.environ.get(env_name or "", "").replace(" ", "")
        if not secret:
            return None
        try:
            import pyotp
        except ImportError:
            logger.error("totp_secret_env set but pyotp is not installed")
            return None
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
        self._link_probes = [{"command": p, "ok": False, "output": None} for p in probes]
        if not probes:
            return True

        deadline = time.monotonic() + self.cfg.link.timeout
        while time.monotonic() < deadline:
            all_ok = True
            for entry in self._link_probes:
                res, _ = await _run_command(entry["command"], timeout=10)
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

    async def _teardown_after_failure(self):
        await self.proxies.stop_all()
        await _run_command(self.cfg.stop.command, self.cfg.stop.timeout)
        await self._kill_running_proc()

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
        self._cancel_health_task()
        self._health_task = asyncio.create_task(self._health_loop())

    def _cancel_health_task(self):
        if self._health_task and not self._health_task.done():
            self._health_task.cancel()

    def _cancel_auto_restart(self):
        if self._auto_task and not self._auto_task.done():
            self._auto_task.cancel()
        self._auto_task = None

    def _log_action(self, action: str, result: CommandResult):
        self._action_logs[action] = ActionLog(action=action, timestamp=time.time(), result=result)

    async def _enter_degraded(self, reason: str):
        """Tunnel is unusable — tear the proxies down before anything can use them."""
        logger.warning("degraded: %s", reason)
        self._set_state(State.DEGRADED)
        await self.proxies.stop_all()

        action = self.cfg.health.on_degraded
        if action == "stop":
            result, _ = await _run_command(self.cfg.stop.command, self.cfg.stop.timeout)
            self._log_action("stop", result)
            await self._kill_running_proc()
        elif action == "reset" and self.cfg.reset:
            result, _ = await _run_command(self.cfg.reset.command, self.cfg.reset.timeout)
            self._log_action("reset", result)
            await self._kill_running_proc()

        self._schedule_auto_restart()

    def _schedule_auto_restart(self):
        cfg = self.cfg.health
        if not cfg.auto_restart:
            return
        if not self._can_auto_start():
            logger.info("auto_restart enabled but re-dial needs an interactive arg — "
                        "waiting for POST /start")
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
                        asyncio.create_task(self.stop())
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
                    async with self._lock:
                        self._last_health_ok = True
                        self._consecutive_failures = 0
                    continue

                async with self._lock:
                    self._last_health_ok = False
                    self._consecutive_failures += 1
                logger.warning("health fail %d/%d", self._consecutive_failures,
                               cfg.consecutive_failures)
                if self._consecutive_failures >= cfg.consecutive_failures:
                    await self._enter_degraded(
                        f"{self._consecutive_failures} consecutive health failures")
                    return

        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error("health loop error: %s", e)
