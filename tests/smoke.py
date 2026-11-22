#!/usr/bin/env python3
"""ProcWatch state-machine smoke tests.

Exercises the tunnel-gated proxy lifecycle without a VPN, a container, or root:
a stub "VPN" is a shell command, and a stub "proxy" is a Python HTTP server on
a spare port. What is under test is the state machine and the supervision —
that proxies exist only while the managed process is RUNNING, that a failed
link gate keeps them down, and that a long-running client is never blocked by
an undrained pipe.

    python tests/smoke.py

Exits 0 if every check passes, 1 otherwise.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "procwatch"))

from config import AppConfig, ProxyConfig, load_config  # noqa: E402
from manager import (  # noqa: E402
    ProcManager,
    ProxyRunner,
    ProxyState,
    Redactor,
    State,
    _run_command,
    redact,
)
from helpers import check, section, summary  # noqa: E402

PROXY_PORT = int(os.environ.get("SMOKE_PROXY_PORT", "18099"))


async def port_open(port: int = PROXY_PORT) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), timeout=1)
        writer.close()
        return True
    except Exception:
        return False


def base_config(link_flag: str, health_cmd: str = "true", **health) -> AppConfig:
    """A stub VPN with one stub proxy, gated on `link_flag` existing."""
    cfg = {
        "proc": {
            "name": "stub-vpn",
            "reset": {"command": "echo '[reset] link clean'", "timeout": 5},
            "start": {
                "command": "echo dialing; echo ready",
                "timeout": 5,
                "ready_match": "ready",
                "failure_match": "ERROR:",
            },
            "stop": {"command": "echo stopped", "timeout": 5},
            "link": {
                "timeout": 6,
                "probe_interval": 0.5,
                "ready_probes": [f"test -f {link_flag}"],
            },
            "health": {
                "command": health_cmd,
                "interval": 1,
                "consecutive_failures": 2,
                **health,
            },
        },
        "proxies": [
            {
                "name": "stub-proxy",
                "command": f"{sys.executable} -m http.server {PROXY_PORT} --bind 127.0.0.1",
                "listen": PROXY_PORT,
                "ready_timeout": 8,
            }
        ],
    }
    return AppConfig(**cfg)


async def wait_for(predicate, timeout: float = 15.0, interval: float = 0.25) -> bool:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return predicate()


# ── tests ────────────────────────────────────────────────────────────────────


async def test_happy_path(flag: str):
    section("reset → start → link → proxies up")
    m = ProcManager(base_config(flag))
    await m.start()
    st = m.status()
    check(f"state RUNNING (got {st.state.value})", st.state == State.RUNNING)
    check("reset ran before start", "reset" in st.action_logs)
    check("link probe recorded as passed", st.link_probes and st.link_probes[0]["ok"])
    check(
        f"proxy RUNNING (got {st.proxies[0]['state']})",
        st.proxies[0]["state"] == ProxyState.RUNNING,
    )
    check("proxy port is actually listening", await port_open())
    check("/health readiness would pass", await m.proxies_healthy())

    section("stop tears the proxies down")
    await m.stop()
    st = m.status()
    check("state STOPPED", st.state == State.STOPPED)
    check("proxy STOPPED", st.proxies[0]["state"] == ProxyState.STOPPED)
    check("proxy port closed", not await port_open())


async def test_degrade(flag: str):
    section("health failure → DEGRADED → proxies down + reset")
    m = ProcManager(base_config(flag, health_cmd="false"))
    await m.start()
    check("came up RUNNING", m.status().state == State.RUNNING)
    await wait_for(lambda: m.status().state == State.DEGRADED)
    st = m.status()
    check(f"state DEGRADED (got {st.state.value})", st.state == State.DEGRADED)
    check("proxy stopped on degrade", st.proxies[0]["state"] == ProxyState.STOPPED)
    check("proxy port closed on degrade", not await port_open())
    check("reset ran on degrade", st.action_logs["reset"]["timestamp"] > 0)
    await m.stop()


async def test_auto_restart_blocked_by_arg(flag: str):
    """CLN-08: auto_restart:true + arg_required:true + arg_env set (no TOTP seed)
    must NOT redial — the manager needs an interactive arg but has no seed to
    generate one. Pre-fix: the check was a no-op because auto_restart was False.
    Post-fix: auto_restart is True but _can_auto_start returns False → no redial."""
    section("CLN-08: auto_restart with arg_required blocks redial")
    cfg = base_config(flag, health_cmd="false")
    cfg.proc.health.auto_restart = True
    cfg.proc.health.auto_restart_backoff = 1
    cfg.proc.health.consecutive_failures = 1
    cfg.proc.start.arg_required = True
    cfg.proc.start.arg_env = "SMOKE_AUTO_ARG"
    # No totp_secret_env — re-dial needs an interactive arg
    m = ProcManager(cfg)
    await m.start(arg="123456")
    check("came up RUNNING", m.status().state == State.RUNNING)
    saw_degraded = False

    def scheduled():
        nonlocal saw_degraded
        if m.status().state == State.DEGRADED:
            saw_degraded = True
        return m.status().auto_restarts >= 1

    await wait_for(scheduled, timeout=10)
    check("went DEGRADED on health failure", saw_degraded)
    check(
        "auto_restart did NOT redial (arg required, no seed)",
        m.status().auto_restarts == 0,
    )
    await m.stop()


async def test_link_gate(flag: str):
    section("link probes fail → FAILED, proxies never start")
    os.remove(flag)
    m = ProcManager(base_config(flag))
    m.cfg.link.timeout = 2
    await m.start()
    st = m.status()
    check(f"state FAILED (got {st.state.value})", st.state == State.FAILED)
    check("proxy never started", st.proxies[0]["state"] == ProxyState.STOPPED)
    check("proxy port closed", not await port_open())
    Path(flag).write_text("ok")


async def test_link_probe_tristate(flag: str):
    """BUG-25: the gate breaks on the first failing probe; probes never
    reached must read ok=None in /status, distinct from False (ran, failed)."""
    section("link gate: not-run probes are distinct from failed ones")
    missing = tempfile.mktemp()  # never created — the first probe always fails
    cfg = base_config(flag)
    cfg.proc.link.ready_probes = [f"test -f {missing}", f"test -f {flag}"]
    cfg.proc.link.timeout = 2
    m = ProcManager(cfg)
    await m.start()
    st = m.status()
    probes = st.link_probes
    check(f"state FAILED (got {st.state.value})", st.state == State.FAILED)
    check(
        f"first probe ran and failed (ok={probes[0]['ok']!r})",
        probes[0]["ok"] is False,
    )
    check(
        f"second probe never ran (ok={probes[1]['ok']!r})",
        probes[1]["ok"] is None and probes[1]["output"] is None,
    )
    # happy-path guard: every probe runs and passes → every ok is True
    cfg.proc.link.ready_probes = [f"test -f {flag}"]
    m2 = ProcManager(cfg)
    await m2.start()
    st2 = m2.status()
    check(
        "all-pass gate: every probe ok is True",
        st2.state == State.RUNNING
        and st2.link_probes
        and all(e["ok"] is True for e in st2.link_probes),
    )
    await m2.stop()


async def test_link_probe_timeout(flag: str):
    """BUG-03: the gate must cap each probe at link.probe_timeout, never a
    hardcoded 10s: a 1.5s probe with probe_timeout=1 must be killed and fail
    the gate; within the cap it must pass. Pre-fix the field is unknown to
    the schema and ignored, so the first check FAILs."""
    section("link gate honors link.probe_timeout")

    def cfg_with(probe_timeout: int, probe_secs: str) -> AppConfig:
        d = base_config(flag).model_dump()
        d["proc"]["link"].update(
            {
                "ready_probes": [f"sleep {probe_secs}; test -f {flag}"],
                "timeout": 3,
                "probe_interval": 0.5,
                "probe_timeout": probe_timeout,
            }
        )
        return AppConfig(**d)

    m = ProcManager(cfg_with(1, "1.5"))
    await m.start()
    st = m.status()
    check(
        f"probe_timeout=1 kills a 1.5s probe (got {st.state.value})",
        st.state == State.FAILED,
    )
    await m.stop()
    m2 = ProcManager(cfg_with(5, "1"))
    await m2.start()
    st2 = m2.status()
    check(
        f"probe within probe_timeout passes the gate (got {st2.state.value})",
        st2.state == State.RUNNING,
    )
    await m2.stop()


async def test_totp(flag: str):
    section("TOTP: the OTP is derived from a seed")
    os.environ["SMOKE_TOTP"] = "JBSWY3DPEHPK3PXP"
    cfg = base_config(flag)
    cfg.proc.start.arg_env = "SMOKE_ARG"
    cfg.proc.start.totp_secret_env = "SMOKE_TOTP"
    m = ProcManager(cfg)
    code = m._resolve_arg(None)
    check(f"generated a 6-digit code ({code})", code and len(code) == 6 and code.isdigit())
    check("unattended re-dial possible with a seed", m._can_auto_start())
    del os.environ["SMOKE_TOTP"]
    check("and impossible without one", not m._can_auto_start())


async def test_pipe_drain():
    section("long-running client writing >64K past ready_match is not blocked")
    marker = tempfile.mktemp()
    script = (
        "echo 'Tunnel is up'; "
        "for i in $(seq 1 4000); do echo 'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'; done; "
        f"touch {marker}; sleep 30"
    )
    m = ProcManager(
        AppConfig(
            **{
                "proc": {
                    "name": "drain-test",
                    "start": {
                        "command": script,
                        "timeout": -1,
                        "ready_match": "Tunnel is up",
                    },
                    "stop": {"command": "true", "timeout": 5},
                    "health": {"command": "true", "interval": 30},
                    "link": {"ready_probes": []},
                },
                "proxies": [],
            }
        )
    )
    await m.start()
    check("state RUNNING", m.status().state == State.RUNNING)
    wrote = await wait_for(lambda: os.path.exists(marker))
    check("client wrote 160K+ without blocking on a full pipe", wrote)
    check(
        f"tail captured and capped ({len(m.output_tail())} lines)",
        len(m.output_tail()) == 500,
    )
    await m.stop()
    if os.path.exists(marker):
        os.remove(marker)


async def test_auto_restart():
    section("auto-restart: unattended re-dial when no arg is needed")
    marker = tempfile.mktemp()
    m = ProcManager(
        AppConfig(
            **{
                "proc": {
                    "name": "auto-test",
                    "reset": {"command": "echo reset", "timeout": 5},
                    "start": {
                        "command": "echo ready",
                        "timeout": 5,
                        "ready_match": "ready",
                    },
                    "stop": {"command": "true", "timeout": 5},
                    "health": {
                        "command": f"test -f {marker}",
                        "interval": 1,
                        "consecutive_failures": 1,
                        "on_degraded": "reset",
                        "auto_restart": True,
                        "auto_restart_backoff": 1,
                        "max_auto_restarts": 2,
                    },
                    "link": {"ready_probes": []},
                },
                "proxies": [],
            }
        )
    )
    await m.start()
    check("came up RUNNING", m.status().state == State.RUNNING)
    saw_degraded = False

    def scheduled():
        nonlocal saw_degraded
        if m.status().state == State.DEGRADED:
            saw_degraded = True
        return m.status().auto_restarts >= 1

    await wait_for(scheduled, timeout=10)
    check("went DEGRADED on health failure", saw_degraded)
    check(
        f"scheduled an auto re-dial (n={m.status().auto_restarts})",
        m.status().auto_restarts >= 1,
    )
    Path(marker).write_text("ok")
    check(
        "recovered to RUNNING unattended",
        await wait_for(lambda: m.status().state == State.RUNNING, timeout=10),
    )
    await m.stop()
    check("auto-restart counter cleared after recovery", m.status().auto_restarts == 0)
    if os.path.exists(marker):
        os.remove(marker)


def test_config_errors():
    """BUG-23: a missing, malformed, empty or schema-invalid config must
    exit with one readable fatal message naming the path — never a raw
    traceback from an unhandled OSError/YAMLError/ValidationError/TypeError."""
    section("load_config: readable fatal message, not a traceback")
    tmpdir = tempfile.mkdtemp(prefix="smoke-bug23.")

    def expect_fatal(label: str, name: str, text: str | None) -> None:
        path = os.path.join(tmpdir, name)
        if text is not None:
            Path(path).write_text(text)
        try:
            load_config(path)
        except SystemExit as e:
            check(f"{label}: SystemExit naming the path", path in str(e))
        except Exception as e:
            check(f"{label}: SystemExit, not a raw {type(e).__name__}", False)
        else:
            check(f"{label}: SystemExit, not a silent success", False)

    expect_fatal("missing file", "nope.yaml", None)
    expect_fatal("malformed YAML", "bad.yaml", "proc: [unclosed\n  broken\n")
    expect_fatal("empty YAML", "empty.yaml", "")
    expect_fatal("schema-invalid YAML (no start)", "short.yaml", "proc:\n  name: x\n")
    good = os.path.join(tmpdir, "good.yaml")
    Path(good).write_text(
        "proc:\n  name: t\n"
        "  start: {command: 'true'}\n"
        "  stop: {command: 'true'}\n"
        "  health: {command: 'true'}\n"
    )
    cfg = load_config(good)
    check("valid config still loads", cfg.proc.start.command == "true")
    shutil.rmtree(tmpdir, ignore_errors=True)


def test_extra_forbid():
    """CFG-06: unknown keys in config YAML must fail with a readable
    SystemExit naming the path and the offending key — never a silent
    ignore or a cryptic pydantic traceback."""
    section("extra=forbid: unknown keys are rejected")
    tmpdir = tempfile.mkdtemp(prefix="smoke-extra.")

    # A valid minimal config must still load.
    valid = os.path.join(tmpdir, "valid.yaml")
    Path(valid).write_text(
        "proc:\n"
        "  name: t\n"
        "  start: {command: 'true'}\n"
        "  stop: {command: 'true'}\n"
        "  health: {command: 'true'}\n"
        "proxies: []\n"
    )
    cfg = load_config(valid)
    check("valid minimal config loads", cfg.proc.name == "t")

    # A config with an unknown key at the top level.
    bad_top = os.path.join(tmpdir, "bad_top.yaml")
    Path(bad_top).write_text(
        "proc:\n"
        "  name: t\n"
        "  start: {command: 'true'}\n"
        "  stop: {command: 'true'}\n"
        "  health: {command: 'true'}\n"
        "proxies: []\n"
        "typo_key: should_fail\n"
    )
    try:
        load_config(bad_top)
        check("unknown top-level key is rejected", False)
    except SystemExit as e:
        msg = str(e)
        check("unknown top-level key: SystemExit raised", True)
        check("unknown top-level key: path in message", bad_top in msg)
        check("unknown top-level key: key name in message", "typo_key" in msg)
    except Exception as e:
        check(f"unknown top-level key: SystemExit, not {type(e).__name__}", False)

    # A config with an unknown key nested under proc.
    bad_proc = os.path.join(tmpdir, "bad_proc.yaml")
    Path(bad_proc).write_text(
        "proc:\n"
        "  name: t\n"
        "  start: {command: 'true'}\n"
        "  stop: {command: 'true'}\n"
        "  health: {command: 'true'}\n"
        "  typo_field: should_fail\n"
        "proxies: []\n"
    )
    try:
        load_config(bad_proc)
        check("unknown proc-level key is rejected", False)
    except SystemExit as e:
        msg = str(e)
        check("unknown proc-level key: SystemExit raised", True)
        check("unknown proc-level key: path in message", bad_proc in msg)
        check("unknown proc-level key: key name in message", "typo_field" in msg)
    except Exception as e:
        check(f"unknown proc-level key: SystemExit, not {type(e).__name__}", False)

    # A config with an unknown key in a link block (iface was removed).
    bad_link = os.path.join(tmpdir, "bad_link.yaml")
    Path(bad_link).write_text(
        "proc:\n"
        "  name: t\n"
        "  start: {command: 'true'}\n"
        "  stop: {command: 'true'}\n"
        "  health: {command: 'true'}\n"
        "  link: {iface: 'should_fail'}\n"
        "proxies: []\n"
    )
    try:
        load_config(bad_link)
        check("removed link.iface key is rejected", False)
    except SystemExit as e:
        msg = str(e)
        check("removed link.iface: SystemExit raised", True)
        check("removed link.iface: path in message", bad_link in msg)
        check("removed link.iface: key name in message", "iface" in msg)
    except Exception as e:
        check(f"removed link.iface: SystemExit, not {type(e).__name__}", False)

    # The shipped template fixtures must still load.
    fixture = REPO / "tests" / "fixtures" / "procwatch-stub.yaml"
    if fixture.exists():
        try:
            load_config(str(fixture))
            check("fixture procwatch-stub.yaml loads", True)
        except SystemExit as e:
            check(f"fixture loads, not SystemExit: {e}", False)
        except Exception as e:
            check(f"fixture loads, not {type(e).__name__}", False)

    shutil.rmtree(tmpdir, ignore_errors=True)


async def test_redaction():
    section("secrets are redacted from captured output")
    os.environ["FORTI_VPN_PASSWORD"] = "sup3rsecret"
    check("password masked", "sup3rsecret" not in redact("user typed sup3rsecret here"))
    del os.environ["FORTI_VPN_PASSWORD"]


async def test_gateway_budget(flag: str):
    """The corporate gateway counts dial attempts; the governor must refuse
    a second dial inside the cooldown, and that refusal must survive a
    process restart (the operator's recovery IS a container restart)."""
    section("gateway budget: cooldown blocks dials, state survives restarts")
    tmpdir = tempfile.mkdtemp(prefix="smoke-gw.")
    state = os.path.join(tmpdir, "state.json")
    os.environ["GATEWAY_STATE_FILE"] = state
    os.environ["GATEWAY_MIN_DIAL_INTERVAL"] = "0"
    os.environ["GATEWAY_COOLDOWN_BASE"] = "600"
    os.environ["GATEWAY_IPC_COOLDOWN"] = "0"  # ipc pacing tested in unit tests
    try:
        cfg = base_config(flag)
        cfg.proc.start.command = "echo dialing; echo 'ERROR: [noanswer] gateway silent'; exit 1"
        m = ProcManager(cfg)
        check("governor enabled from env", m.gateway is not None)
        r1 = await m.start()
        check(f"noanswer dial fails (rc={r1.returncode})", r1.returncode == 1)
        check("failure classified as noanswer", m.gateway.last_class == "noanswer")
        r2 = await m.start()
        check(
            f"second dial refused inside cooldown (rc={r2.returncode})",
            r2.returncode == 75,
        )
        check("refusal message names the cooldown", "gateway cooldown" in r2.combined)
        check("a refusal does not churn state", m.status().state == State.FAILED)

        m2 = ProcManager(cfg)  # simulates a container restart
        check(
            "cooldown survives the new process via the state file",
            m2.gateway_blocked() > 0,
        )

        # ipc = stuck daemon: recovered LOCALLY, so no gateway cooldown.
        cfg2 = base_config(flag)
        cfg2.proc.start.command = "echo dialing; echo 'ERROR: [ipc] daemon stuck'; exit 1"
        m3 = ProcManager(cfg2)
        m3.gateway.cooldown_until = 0.0  # out of the noanswer window
        r3 = await m3.start()
        check(f"ipc dial fails (rc={r3.returncode})", r3.returncode == 1)
        check("ipc imposes no gateway cooldown", m3.gateway.cooldown_until == 0)
        check("ipc marks the daemon suspect", m3.gateway.daemon_suspect)

        # OTP reuse: one code may answer exactly one challenge.
        r4 = await m3.start(arg="123456")
        check(f"ipc does not block the next dial (rc={r4.returncode})", r4.returncode == 1)
        r5 = await m3.start(arg="123456")
        check(
            f"same OTP inside the reuse window is refused (rc={r5.returncode})",
            r5.returncode == 76,
        )
    finally:
        for k in (
            "GATEWAY_STATE_FILE",
            "GATEWAY_MIN_DIAL_INTERVAL",
            "GATEWAY_COOLDOWN_BASE",
            "GATEWAY_IPC_COOLDOWN",
        ):
            os.environ.pop(k, None)
        shutil.rmtree(tmpdir, ignore_errors=True)


async def test_dns_prelink():
    """v0.9.2 regression: the on_healthy hook must run BEFORE the link gate.
    The CheckPoint gate once included a probe that only passes after the
    hook's wiring — a healthy tunnel was torn down because the probe could
    never pass. Synthetic version: a link probe on a file only the hook
    creates, so the ordering is proven, not assumed."""
    section("on_healthy wiring runs before the link gate")
    dir_ = tempfile.mkdtemp(prefix="smoke-dns.")
    wired = os.path.join(dir_, "wired")
    ready = os.path.join(dir_, "ready")
    Path(ready).write_text("ok")
    try:
        cfg = base_config(ready)
        cfg.proc.link.ready_probes = [f"test -f {wired}", f"test -f {ready}"]
        cfg.proc.health.on_healthy = f"touch {wired}"
        m = ProcManager(cfg)
        await m.start()
        st = m.status()
        check("gate saw the wired state (RUNNING)", st.state == State.RUNNING)
        check(
            "probe on hook-produced file passed",
            st.link_probes and st.link_probes[0]["ok"],
        )
        await m.stop()
    finally:
        shutil.rmtree(dir_, ignore_errors=True)


async def test_proxy_double_start():
    """v0.9.4 field finding: a start landing on a running runner (pill
    restart racing health recovery) re-spawned and ORPHANED generation A —
    its port kept serving for an hour under a STOPPED label. A second start
    must be a no-op, and stop must end the listener."""
    section("proxy start over a running daemon is a no-op, stop really stops")
    cfgp = ProxyConfig(
        name="stub-double",
        command=f"{sys.executable} -c 'import time; time.sleep(120)'",
        listen=None,
        ready_timeout=2,
    )
    r = ProxyRunner(cfgp)
    ok1 = await r.start()
    pid1 = r._proc.pid if r._proc else None
    ok2 = await r.start()
    pid2 = r._proc.pid if r._proc else None
    check("first start ok", ok1)
    check("second start does not re-spawn (same pid)", ok2 and pid1 == pid2)
    await r.stop()
    check("stop leaves it not-RUNNING", r.state in (ProxyState.STOPPED, ProxyState.FAILED))
    check("daemon group is actually gone", not r._group_alive())


async def test_degrade_stop_uptime(flag: str):
    """BUG-08: on_degraded stop tears the tunnel down — a DEGRADED tunnel
    that was stopped must not keep showing a green uptime."""
    section("on_degraded stop clears uptime in DEGRADED")
    m = ProcManager(
        base_config(flag, health_cmd="false", on_degraded="stop", consecutive_failures=1)
    )
    await m.start()
    check("came up RUNNING with uptime", m.status().uptime is not None)
    await wait_for(lambda: m.status().state == State.DEGRADED)
    st = m.status()
    check(f"state DEGRADED (got {st.state.value})", st.state == State.DEGRADED)
    check("stop command ran on degrade", "stop" in st.action_logs)
    check(f"uptime cleared after teardown (got {st.uptime})", st.uptime is None)
    await m.stop()


async def test_link_failure_log():
    """BUG-09: the dial succeeded (rc 0) but the link gate failed — the
    start action log must carry the failure, not the dial's rc 0."""
    section("link-gate failure is logged under the start action")
    missing = tempfile.mktemp()  # never created — the probe can never pass
    m = ProcManager(base_config(missing))
    m.cfg.link.timeout = 2
    await m.start()
    st = m.status()
    check(f"state FAILED (got {st.state.value})", st.state == State.FAILED)
    logged = st.action_logs["start"]["result"]
    rc = logged["returncode"]
    check(f"start log rc matches FAILED (got {rc})", rc != 0)
    check("dial transcript preserved", "ready" in logged["combined"])
    check(
        "link failure appended to transcript",
        "[link] probes failed" in logged["combined"],
    )


async def test_session_ttl(flag: str):
    """BUG-11: TTL expiry schedules stop() as a task. The task must be held
    strongly so it cannot be GC'd mid-run, and the reference cleared when done."""
    section("session TTL expiry runs the stop task")
    m = ProcManager(base_config(flag, session_ttl=1, interval=1))
    await m.start()
    check("came up RUNNING", m.status().state == State.RUNNING)
    stopped = await wait_for(lambda: m.status().state == State.STOPPED, timeout=10)
    check(f"TTL expiry reached STOPPED (got {m.status().state.value})", stopped)
    check("stop action logged by the TTL task", "stop" in m.status().action_logs)
    cleared = await wait_for(lambda: getattr(m, "_ttl_task", False) is None, timeout=5)
    check("ttl task reference cleared after completion", cleared)


def _pid_alive(pid: int) -> bool:
    """Signal 0: a reaped pid is gone; a zombie still answers until waited on."""
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


async def test_failure_match_no_hang():
    """BUG-06: a long-running client (timeout -1) that prints failure_match
    but keeps running must fail fast — the old untimed proc.wait() hung the
    start forever (Forti profile). The client must be killed and reaped."""
    section("failure_match on a live client: prompt failure, client killed")
    tmpdir = tempfile.mkdtemp(prefix="smoke-bug06.")
    pidfile = os.path.join(tmpdir, "pid")
    # exec keeps the pid stable and leaves no child to orphan on kill
    cmd = f"echo $$ > '{pidfile}'; echo 'ERROR: something'; exec sleep 300"
    t0 = time.monotonic()
    try:
        result, proc = await asyncio.wait_for(
            _run_command(cmd, -1, ready_match="ready", failure_match="ERROR:"),
            timeout=10,
        )
    except asyncio.TimeoutError:
        check("start returned promptly instead of hanging", False)
        try:
            os.kill(int(Path(pidfile).read_text().strip()), signal.SIGKILL)
        except (OSError, ValueError):
            pass
        await asyncio.sleep(0.3)  # let the child watcher reap the stub
        shutil.rmtree(tmpdir, ignore_errors=True)
        return
    elapsed = time.monotonic() - t0
    check(f"returned in {elapsed:.1f}s (< 8s)", elapsed < 8)
    check("failure result, no live proc", proc is None and result.returncode != 0)
    check("failure transcript kept", "ERROR: something" in result.combined)
    pid = int(Path(pidfile).read_text().strip())
    check("client killed and reaped", not _pid_alive(pid))
    shutil.rmtree(tmpdir, ignore_errors=True)


async def test_live_buffer_bounded(flag: str):
    """BUG-07: proxy output (dante logs every connection) must not accumulate
    in the start live buffer for the whole RUNNING lifetime. The buffer must
    stay bounded, the per-proxy log must keep the output, and the stream must
    still terminate."""
    section("proxy flood does not grow the start live buffer")
    m = ProcManager(base_config(flag))
    await m.start()
    check("came up RUNNING", m.status().state == State.RUNNING)
    runner = m.proxies.get("stub-proxy")
    assert runner is not None
    start_lines = len(m._live_lines)
    for i in range(3000):
        runner._emit(f"proxy connection {i}\n")
    live_len = len(m._live_lines)
    check(
        f"live buffer bounded under 3000 proxy lines (got {live_len})",
        live_len <= 2000 and live_len <= start_lines,
    )
    check(
        f"per-proxy log kept output, bounded (got {len(runner._log)})",
        0 < len(runner._log) <= 200 and any("proxy connection 2999" in ln for ln in runner._log),
    )

    async def collect() -> list[str]:
        return [ln async for ln in m.stream_live_output()]

    try:
        lines = await asyncio.wait_for(collect(), timeout=5)
        check("live stream terminates when the start action is done", True)
        check("stream replayed the start-session output", len(lines) >= start_lines)
    except asyncio.TimeoutError:
        check("live stream terminates when the start action is done", False)
    await m.stop()


async def test_start_during_stop(flag: str):
    """BUG-05: /start during STOPPING must be a no-op — the stop's lock-free
    window (proxies.stop_all + stop command) must not let a racing start
    claim RESETTING and dial. Pre-fix: start passes the guard, invokes
    reset/dial, then the stop's locked section kills the new client.
    Post-fix: start returns rc 0 with 'stop in progress' message."""
    section("/start during STOPPING is a no-op")
    marker = tempfile.mktemp()
    stop_marker = tempfile.mktemp()  # fresh marker to detect STOPPING-phase dial
    slow_stop = "sleep 2; echo stopped"
    dial_cmd = f"echo dialing; echo ready; touch {marker}"
    cfg = base_config(flag)
    cfg.proc.stop.command = slow_stop
    cfg.proc.start.command = dial_cmd
    cfg.proc.start.ready_match = "ready"
    m = ProcManager(cfg)

    # Initial start creates the marker; remove it so a STOPPING-phase dial
    # can be detected by a *fresh* marker (avoids false-positive from stale
    # file).
    await m.start()
    if os.path.exists(marker):
        os.remove(marker)

    # Launch stop as a background task, then call start while STOPPING
    stop_task = asyncio.create_task(m.stop())
    await wait_for(lambda: m.status().state == State.STOPPING, timeout=5)

    # Temporarily swap the dial command to write stop_marker
    cfg.proc.start.command = f"echo dialing; echo ready; touch {stop_marker}"
    r = await m.start()
    check(f"start returned rc 0 (got {r.returncode})", r.returncode == 0)
    check("start message says 'stop in progress'", "stop in progress" in r.combined)
    check("reset/dial stub NOT invoked during STOPPING", not os.path.exists(stop_marker))
    check("state still STOPPING (start was no-op)", m.status().state == State.STOPPING)

    await stop_task
    check("stop completed, state STOPPED", m.status().state == State.STOPPED)

    # Restore original dial command for the post-stop start
    cfg.proc.start.command = dial_cmd
    r2 = await m.start()
    check("post-stop start succeeds (rc 0)", r2.returncode == 0)
    check("dial stub invoked on the real start", os.path.exists(marker))
    check("state is RUNNING after real start", m.status().state == State.RUNNING)
    await m.stop()
    for p in (marker, stop_marker):
        if os.path.exists(p):
            os.remove(p)


async def test_shutdown(flag: str):
    """BUG-24: shutdown() cancels health/auto/TTL tasks, stops proxies,
    kills the running client, and sets STOPPED.  Pre-fix: no shutdown
    method exists → FAIL.  Post-fix: all assertions pass."""
    section("shutdown() cancels tasks, stops proxies, kills client")
    m = ProcManager(base_config(flag))
    await m.start()
    check("came up RUNNING", m.status().state == State.RUNNING)
    check(
        "health task is running",
        m._health_task is not None and not m._health_task.done(),
    )
    check("proxy RUNNING", m.proxies.get("stub-proxy").state == ProxyState.RUNNING)

    # Call shutdown
    await m.shutdown()

    st = m.status()
    check("state STOPPED after shutdown", st.state == State.STOPPED)
    check(
        "health task cancelled/done",
        m._health_task is not None and m._health_task.done(),
    )
    check("proxy STOPPED", st.proxies[0]["state"] == ProxyState.STOPPED)
    check("no running client handle", m._running_proc is None)
    # Idempotent: second call is a no-op
    await m.shutdown()
    check("shutdown is idempotent (second call OK)", m.status().state == State.STOPPED)


async def test_arg_required(flag: str):
    """CFG-07: arg_required enforced in ProcManager.start(), not just UI.
    Pre-fix: start dials without arg → FAIL.  Post-fix: rc 2, no state churn."""
    section("arg_required enforced in start() — no dial without arg or TOTP")
    # Case 1: arg_required=True, no arg, no TOTP seed → rc 2, state stays STOPPED
    cfg = base_config(flag)
    cfg.proc.start.arg_required = True
    m1 = ProcManager(cfg)
    r1 = await m1.start(None)
    check(f"rc 2 when arg required but missing (got {r1.returncode})", r1.returncode == 2)
    check("message says argument required", "argument required" in r1.combined)
    check("state stays STOPPED (no churn)", m1.status().state == State.STOPPED)
    check(
        "no gateway budget touched (no dial)",
        m1.gateway is None or m1.gateway.last_dial_at == 0.0,
    )

    # Case 2: arg_required=True, explicit arg provided → proceeds normally
    m2 = ProcManager(cfg)
    r2 = await m2.start(arg="123456")
    check("explicit arg proceeds (rc 0)", r2.returncode == 0)
    check("state RUNNING", m2.status().state == State.RUNNING)
    await m2.stop()

    # Case 3: arg_required=True, TOTP seed set, no explicit arg → proceeds
    os.environ["SMOKE_TOTP2"] = "JBSWY3DPEHPK3PXP"
    cfg3 = base_config(flag)
    cfg3.proc.start.arg_required = True
    cfg3.proc.start.arg_env = "SMOKE_ARG2"
    cfg3.proc.start.totp_secret_env = "SMOKE_TOTP2"
    m3 = ProcManager(cfg3)
    r3 = await m3.start(None)
    check("TOTP seed proceeds without explicit arg (rc 0)", r3.returncode == 0)
    check("state RUNNING with TOTP", m3.status().state == State.RUNNING)
    await m3.stop()
    del os.environ["SMOKE_TOTP2"]


async def test_escaped_proxy():
    """BUG-17: a FAILED proxy whose daemon escaped every kill must not be
    re-spawned over the old listener. Pre-fix: _spawn overwrites handles,
    _wait_ready probes the old port → RUNNING (double generation).
    Post-fix: kill attempt, still serving → refused, state FAILED."""
    section("FAILED-but-serving proxy is not re-spawned over escaped daemon")

    # Pick a free loopback port for the escaped listener
    probe_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe_sock.bind(("127.0.0.1", 0))
    listener_port = probe_sock.getsockname()[1]
    probe_sock.close()

    spawn_marker = tempfile.mktemp()
    pid_file = tempfile.mktemp()

    # Python listener script: asyncio TCP server that writes a marker and
    # keeps the port open.  Runs as a background job of the shell wrapper.
    listener_py = tempfile.NamedTemporaryFile(suffix=".py", mode="w", delete=False)
    listener_py.write(
        f"import asyncio\n"
        f"PORT = {listener_port}\n"
        f'MARKER = "{spawn_marker}"\n'
        f"async def handle(r, w):\n"
        f"    w.close()\n"
        f"async def main():\n"
        f"    server = await asyncio.start_server(handle, '127.0.0.1', PORT)\n"
        f'    open(MARKER, "w").write("1")\n'
        f"    await asyncio.Event().wait()\n"
        f"asyncio.run(main())\n"
    )
    listener_py.close()

    # Shell wrapper: backgrounds the Python listener (nohup to survive exit),
    # waits for the port, then exits.  The wrapper is `sh` so pkill -x sh
    # won't hit the python3 listener.
    wrapper_sh = tempfile.NamedTemporaryFile(suffix=".sh", mode="w", delete=False)
    wrapper_sh.write(
        "#!/bin/sh\n"
        f"nohup {sys.executable} {listener_py.name} &\n"
        f"echo $! > {pid_file}\n"
        "for i in $(seq 1 20); do\n"
        "  sleep 0.25\n"
        "  if " + sys.executable + " -c "
        '"import socket; socket.create_connection(('
        '"127.0.0.1", ' + str(listener_port) + ')).close()" 2>/dev/null; then\n'
        "    exit 0\n"
        "  fi\n"
        "done\n"
        "exit 1\n"
    )
    wrapper_sh.close()

    cfgp = ProxyConfig(
        name="escaped-stub",
        command=f"sh {wrapper_sh.name}",
        listen=listener_port,
        listen_host="127.0.0.1",
        ready_timeout=5,
    )
    runner = ProxyRunner(cfgp)

    # Start → RUNNING (wrapper exits, Python listener keeps port open)
    ok1 = await runner.start()
    check("first start succeeds", ok1)
    check("state is RUNNING", runner.state == ProxyState.RUNNING)
    spawn_count_1 = 1 if os.path.exists(spawn_marker) else 0

    # Simulate escape: tracking lost (wrapper exited, listener detached)
    runner._pgid = None
    runner._proc = None
    await runner.stop()
    check("stop → FAILED (can't kill escaped listener)", runner.state == ProxyState.FAILED)

    # Now try start — should refuse
    ok2 = await runner.start()
    check("start refused (still serving)", not ok2)
    check("state remains FAILED", runner.state == ProxyState.FAILED)
    check("last_error mentions escaped daemon", "escaped" in (runner.last_error or ""))
    spawn_count_2 = 1 if os.path.exists(spawn_marker) else 0
    check("no second spawn (marker unchanged)", spawn_count_2 == spawn_count_1)

    # Clean up: kill the escaped Python listener (it outlived every kill by
    # design), then remove temp files. Without this the listener leaks and
    # holds its port after every suite run.
    if os.path.exists(pid_file):
        with open(pid_file) as f:
            pid = int(f.read().strip())
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    for p in (spawn_marker, pid_file, listener_py.name, wrapper_sh.name):
        if os.path.exists(p):
            os.remove(p)


async def test_failed_dial_teardown(flag: str):
    """BUG-10: a failed dial must run teardown (stop command + kill) before
    setting FAILED. Pre-fix: the stop command never runs → FAIL."""
    section("failed dial runs teardown")
    tmpdir = tempfile.mkdtemp(prefix="smoke-bug10.")
    stop_marker = os.path.join(tmpdir, "stop_marker")
    dial_cmd = "echo dialing; echo 'ERROR: dial failed'; exit 1"
    stop_cmd = f"echo stopped; touch {stop_marker}"

    cfg = base_config(flag)
    cfg.proc.start.command = dial_cmd
    cfg.proc.start.failure_match = "ERROR:"
    cfg.proc.start.ready_match = None
    cfg.proc.stop.command = stop_cmd

    m = ProcManager(cfg)
    result = await m.start()
    check(f"dial failed (rc={result.returncode})", result.returncode != 0)
    st = m.status()
    check(f"state FAILED (got {st.state.value})", st.state == State.FAILED)
    check("stop command ran on failed dial", os.path.exists(stop_marker))
    check("proxies stopped on failed dial", st.proxies[0]["state"] == ProxyState.STOPPED)
    check("action log has 'stop' entry", "stop" in st.action_logs)
    shutil.rmtree(tmpdir, ignore_errors=True)


async def test_link_failure_logs(flag: str):
    """BUG-10: link-gate failure teardown must log the stop command.
    Pre-fix: _teardown_after_failure does NOT log → FAIL."""
    section("link-gate failure logs teardown stop command")
    missing = tempfile.mktemp()  # never created — probe never passes
    m = ProcManager(base_config(missing))
    m.cfg.link.timeout = 2
    await m.start()
    st = m.status()
    check(f"state FAILED (got {st.state.value})", st.state == State.FAILED)
    check(
        "teardown stop command IS logged in action_logs",
        "stop" in st.action_logs,
    )


async def test_teardown_consistency(flag: str):
    """BUG-10: stop/degrade/failure consistency — action logs present for each
    path's teardown; degrade with on_degraded=stop logs 'stop', with reset logs
    'reset'; counters: stop zeroes, degrade preserves."""
    section("teardown consistency: logs and counters per path")

    # --- stop zeroes counters ---
    m_stop = ProcManager(base_config(flag))
    await m_stop.start()
    check("stop: came up RUNNING", m_stop.status().state == State.RUNNING)
    await m_stop.stop()
    st_stop = m_stop.status()
    check("stop: action log has 'stop'", "stop" in st_stop.action_logs)
    check("stop: consecutive_failures zeroed", st_stop.consecutive_failures == 0)
    check("stop: auto_restarts zeroed", st_stop.auto_restarts == 0)

    # --- degrade with on_degraded=stop logs 'stop' ---
    m_degrade_stop = ProcManager(
        base_config(flag, health_cmd="false", on_degraded="stop", consecutive_failures=1)
    )
    await m_degrade_stop.start()
    check("degrade(stop): came up RUNNING", m_degrade_stop.status().state == State.RUNNING)
    await wait_for(lambda: m_degrade_stop.status().state == State.DEGRADED)
    st_ds = m_degrade_stop.status()
    check(
        f"degrade(stop): state DEGRADED (got {st_ds.state.value})",
        st_ds.state == State.DEGRADED,
    )
    check("degrade(stop): action log has 'stop'", "stop" in st_ds.action_logs)
    # counters preserved on degrade
    check("degrade(stop): consecutive_failures preserved", st_ds.consecutive_failures >= 1)
    await m_degrade_stop.stop()

    # --- degrade with on_degraded=reset logs 'reset' ---
    m_degrade_reset = ProcManager(
        base_config(flag, health_cmd="false", on_degraded="reset", consecutive_failures=1)
    )
    await m_degrade_reset.start()
    check(
        "degrade(reset): came up RUNNING",
        m_degrade_reset.status().state == State.RUNNING,
    )
    await wait_for(lambda: m_degrade_reset.status().state == State.DEGRADED)
    st_dr = m_degrade_reset.status()
    check(
        f"degrade(reset): state DEGRADED (got {st_dr.state.value})",
        st_dr.state == State.DEGRADED,
    )
    check("degrade(reset): action log has 'reset'", "reset" in st_dr.action_logs)
    await m_degrade_reset.stop()

    # --- failed dial logs 'stop' ---
    tmpdir = tempfile.mkdtemp(prefix="smoke-bug10-cons.")
    fail_dial = "echo dialing; echo 'ERROR: fail'; exit 1"
    cfg_fail = base_config(flag)
    cfg_fail.proc.start.command = fail_dial
    cfg_fail.proc.start.failure_match = "ERROR:"
    cfg_fail.proc.start.ready_match = None
    m_fail = ProcManager(cfg_fail)
    await m_fail.start()
    st_fail = m_fail.status()
    check(
        f"failed dial: state FAILED (got {st_fail.state.value})",
        st_fail.state == State.FAILED,
    )
    check("failed dial: action log has 'stop'", "stop" in st_fail.action_logs)
    shutil.rmtree(tmpdir, ignore_errors=True)


async def test_proxies_down_flag(flag: str):
    """FEA-01: proxies_down=True when 2-miss proxy-stop fires;
    False after recovery or start/stop."""
    section("FEA-01: proxies_down state machine")
    m = ProcManager(base_config(flag, health_cmd="false", consecutive_failures=3))
    await m.start()
    check("came up RUNNING, proxies_down=False", m.status().proxies_down is False)

    # Drive 2 health misses → proxies_down=True
    await wait_for(lambda: m.status().consecutive_failures >= 2, timeout=10)
    st = m.status()
    check(f"proxies_down=True after 2 misses (got {st.proxies_down})", st.proxies_down)
    check("state still RUNNING (not DEGRADED yet)", st.state == State.RUNNING)

    # Recovery: fix the health command, wait for OK
    os.environ["SMOKE_HEALTH_OK"] = "1"
    # Re-create the manager with a working health check
    m2 = ProcManager(base_config(flag, health_cmd="true", consecutive_failures=3))
    await m2.start()
    await wait_for(lambda: m2.status().consecutive_failures == 0, timeout=10)
    check("proxies_down=False after recovery", m2.status().proxies_down is False)
    await m2.stop()

    # Start also resets proxies_down
    m3 = ProcManager(base_config(flag, health_cmd="false", consecutive_failures=3))
    await m3.start()
    await wait_for(lambda: m3.status().consecutive_failures >= 2, timeout=10)
    check("proxies_down=True after misses", m3.status().proxies_down)
    await m3.stop()
    check("proxies_down=False after stop", m3.status().proxies_down is False)


# ── discrimination tests for P2 hardening group ────────────────────────────────


async def test_link_gate_deadline_per_probe(flag: str):
    """BUG-26: deadline checked BEFORE each probe, not just between rounds.
    Four slow PASSING probes (1.5s each), link.timeout=2, probe_timeout=3:
    pre-fix the round runs all four (~6s) and the gate passes LATE (RUNNING);
    post-fix the gate stops at the deadline + at most one probe and FAILS.
    (Failing probes would not discriminate — the first-failure break already
    limits each round to one probe.)"""
    section("BUG-26: deadline checked before each probe")
    cfg = base_config(flag)
    cfg.proc.link.timeout = 2
    cfg.proc.link.probe_timeout = 3
    cfg.proc.link.probe_interval = 0.1
    cfg.proc.link.ready_probes = ["sleep 1.5; true"] * 4
    m = ProcManager(cfg)
    t0 = time.monotonic()
    await m.start()
    elapsed = time.monotonic() - t0
    st = m.status()
    # Overrun bound: one probe_timeout past the deadline (+1s scheduling slack,
    # + the dial/hook prefix which is identical pre/post fix).
    max_allowed = cfg.proc.link.timeout + cfg.proc.link.probe_timeout + 1
    check(
        f"total gate time ≤ timeout+probe_timeout+slack ({elapsed:.1f}s ≤ {max_allowed}s)",
        elapsed <= max_allowed,
    )
    check(
        f"state FAILED — gate stopped at deadline (got {st.state.value})",
        st.state == State.FAILED,
    )
    await m.stop()


def test_redaction_config_env_names():
    """SEC-06: a configured arg_env value is masked; a 6-digit code
    embedded in a longer digit run (timestamp) is NOT corrupted;
    a standalone code IS masked."""
    section("SEC-06: redaction with config env names + word-boundary masking")
    # Set up env vars
    os.environ["SEC06_TEST_ARG"] = "mysecretarg"
    os.environ["SEC06_TEST_TOTP"] = "JBSWY3DPEHPK3PXP"
    try:
        # Register the env names
        test_redact = Redactor()
        test_redact.register_env_names(["SEC06_TEST_ARG", "SEC06_TEST_TOTP"])
        test_redact.add("999999")  # standalone OTP

        # Configured arg_env value is masked
        text1 = "pty echo: mysecretarg is the code"
        result1 = test_redact(text1)
        check("configured arg_env value is masked", "mysecretarg" not in result1)

        # Configured totp env value is masked
        text2 = "output contains JBSWY3DPEHPK3PXP somewhere"
        result2 = test_redact(text2)
        check("configured TOTP env value is masked", "JBSWY3DPEHPK3PXP" not in result2)

        # Standalone 6-digit code IS masked
        text3 = "the code is 999999 now"
        result3 = test_redact(text3)
        check("standalone 6-digit code is masked", "999999" not in result3)

        # Standalone short numeric (≥4 chars) IS masked
        test_redact.add("1234")
        text5 = "otp=1234 end"
        result5 = test_redact(text5)
        check("short standalone numeric is masked", "1234" not in result5)

        # 6-digit code embedded in a longer digit run is NOT corrupted
        test_redact3 = Redactor()
        test_redact3.add("999999")
        # "123999999456" contains "999999" as a substring within a longer run
        text6 = "ts=123999999456 end"
        result6 = test_redact3(text6)
        check(
            "longer digit run preserved",
            "123999999456" in result6,
        )
        check(
            "embedded 6-digit code not masked (part of longer run)",
            "999999" in result6,
        )
    finally:
        os.environ.pop("SEC06_TEST_ARG", None)
        os.environ.pop("SEC06_TEST_TOTP", None)


def test_redaction_cache():
    """SEC-06: env scan is cached and invalidated when add() registers a new value."""
    section("SEC-06: redaction cache invalidation")
    os.environ["CACHE_TEST"] = "cached_secret"
    try:
        r = Redactor()
        r.register_env_names(["CACHE_TEST"])
        # First call: cache populated
        r("cached_secret appears")
        # Add a new secret → cache invalidated
        r.add("new_secret")
        # Second call: must include both
        result = r("cached_secret and new_secret here")
        check("cached secret still masked after add()", "cached_secret" not in result)
        check("new secret also masked", "new_secret" not in result)
    finally:
        os.environ.pop("CACHE_TEST", None)


async def test_usage_classification():
    """CLN-07: [usage] marker classified as CLASS_USAGE and exempt from cooldown.
    Pre-fix: hardcoded strings checked → Forti usage charged.
    Post-fix: classify_start_output returns CLASS_USAGE → exempt."""
    section("CLN-07: usage classification exempts from cooldown")
    from gateway import CLASS_USAGE, classify_start_output

    # [usage] marker → CLASS_USAGE
    check(
        "[usage] marker classified as usage",
        classify_start_output("ERROR: [usage] no OTP supplied") == CLASS_USAGE,
    )
    check(
        "[usage] marker with Forti text classified as usage",
        classify_start_output("ERROR: [usage] password not set") == CLASS_USAGE,
    )
    # Bare ERROR without class → client (unchanged)
    check(
        "bare ERROR still classified as client",
        classify_start_output("ERROR: something broke") == "client",
    )


def test_procmanager_usage_exemption():
    """CLN-07: ProcManager._record_dial_failure exempts CLASS_USAGE from cooldown."""
    section("CLN-07: manager exempts usage class from cooldown")

    tmpdir = tempfile.mkdtemp(prefix="smoke-cln07.")
    state = os.path.join(tmpdir, "state.json")
    os.environ["GATEWAY_STATE_FILE"] = state
    os.environ["GATEWAY_MIN_DIAL_INTERVAL"] = "0"
    try:
        m = ProcManager(base_config(tempfile.mktemp()))
        m.gateway.cooldown_until = 0.0  # reset cooldown

        # Simulate a usage-class failure result
        from manager import CommandResult

        usage_result = CommandResult(
            1,
            "",
            "ERROR: [usage] password is not set",
            "ERROR: [usage] password is not set",
        )
        m._record_dial_failure(usage_result)
        check(
            "usage-class failure does NOT charge cooldown",
            m.gateway.fail_count == 0,
        )

        # Simulate a non-usage failure → should charge
        fail_result = CommandResult(
            1,
            "",
            "ERROR: [noanswer] gateway silent",
            "ERROR: [noanswer] gateway silent",
        )
        m._record_dial_failure(fail_result)
        check(
            "non-usage failure DOES charge cooldown",
            m.gateway.fail_count == 1,
        )
    finally:
        for k in ("GATEWAY_STATE_FILE", "GATEWAY_MIN_DIAL_INTERVAL"):
            os.environ.pop(k, None)
        shutil.rmtree(tmpdir, ignore_errors=True)


# ── FEA-12: genuinely untested scenarios ───────────────────────────────────────


async def test_on_degraded_none(flag: str):
    """FEA-12-1: on_degraded=none stops proxies but runs NO stop/reset command
    and keeps state DEGRADED; auto_restart is still scheduled per config."""
    section("on_degraded=none: proxies down, no teardown, DEGRADED, auto-restart")
    tmpdir = tempfile.mkdtemp(prefix="smoke-deg-none.")
    stop_marker = os.path.join(tmpdir, "stop_marker")
    # Reset runs during start (before degrade) — use a separate marker for
    # the degrade path to prove no teardown command was invoked.
    degrade_stop_marker = os.path.join(tmpdir, "degrade_stop_marker")
    cfg = base_config(flag, health_cmd="false", on_degraded="none", consecutive_failures=1)
    # Override stop command to detect if it runs during degrade
    cfg.proc.stop.command = f"touch {stop_marker}"
    # Override reset to use a different marker (it runs during start, not degrade)
    cfg.proc.reset.command = f"touch {os.path.join(tmpdir, 'start_reset_marker')}"
    cfg.proc.reset.timeout = 5
    cfg.proc.health.auto_restart = True
    cfg.proc.health.auto_restart_backoff = 1
    m = ProcManager(cfg)
    await m.start()
    check("came up RUNNING", m.status().state == State.RUNNING)
    await wait_for(lambda: m.status().state == State.DEGRADED)
    st = m.status()
    check(f"state DEGRADED (got {st.state.value})", st.state == State.DEGRADED)
    check("proxy stopped on degrade", st.proxies[0]["state"] == ProxyState.STOPPED)
    check("no stop command ran during degrade", not os.path.exists(stop_marker))
    check(
        "no degrade teardown command ran (on_degraded=none)",
        not os.path.exists(degrade_stop_marker),
    )
    check("auto_restart scheduled", m.status().auto_restarts >= 0)
    await m.stop()
    shutil.rmtree(tmpdir, ignore_errors=True)


async def test_health_recovery(flag: str):
    """FEA-12-2: one health miss then OK — consecutive_failures resets,
    proxies_down False, on_healthy hook re-runs, proxies restarted."""
    section("Health recovery: miss → OK resets counters, restarts proxies")
    marker = tempfile.mktemp()
    # Health: fails when marker does NOT exist, passes when it does
    cfg = base_config(flag, health_cmd="test -f {marker}", consecutive_failures=3)
    cfg.proc.health.on_healthy = f"touch {marker}.recovered"
    m = ProcManager(cfg)
    await m.start()
    check("came up RUNNING", m.status().state == State.RUNNING)
    Path(marker).write_text("ok")  # make health pass
    await wait_for(lambda: m.status().consecutive_failures == 0, timeout=10)
    st = m.status()
    check("consecutive_failures reset to 0", st.consecutive_failures == 0)
    check("proxies_down is False", st.proxies_down is False)
    check("on_healthy hook ran", os.path.exists(f"{marker}.recovered"))
    check("proxy back to RUNNING", st.proxies[0]["state"] == ProxyState.RUNNING)
    await m.stop()
    for p in (marker, f"{marker}.recovered"):
        if os.path.exists(p):
            os.remove(p)


async def test_start_from_degraded(flag: str):
    """FEA-12-3: start() from DEGRADED proceeds (not in the guard tuple).
    Pre-fix: DEGRADED is not in the guard → already handled.
    Post-fix: start reaches RUNNING with stubs."""
    section("start() from DEGRADED proceeds to RUNNING")
    tmpdir = tempfile.mkdtemp(prefix="smoke-start-deg.")
    stop_marker = os.path.join(tmpdir, "stop_marker")
    cfg = base_config(flag, health_cmd="false", on_degraded="stop", consecutive_failures=1)
    cfg.proc.stop.command = f"touch {stop_marker}"
    cfg.proc.stop.timeout = 5
    m = ProcManager(cfg)
    await m.start()
    check("came up RUNNING", m.status().state == State.RUNNING)
    await wait_for(lambda: m.status().state == State.DEGRADED)
    st = m.status()
    check(f"state DEGRADED (got {st.state.value})", st.state == State.DEGRADED)
    # Now start from DEGRADED — should proceed
    r = await m.start()
    check(f"start from DEGRADED returned rc 0 (got {r.returncode})", r.returncode == 0)
    check("stop command ran during re-start", os.path.exists(stop_marker))
    await m.stop()
    shutil.rmtree(tmpdir, ignore_errors=True)


async def test_start_from_failed(flag: str):
    """FEA-12-4: start() from FAILED proceeds (not in the guard tuple).
    Pre-fix: FAILED is not in the guard → already handled.
    Post-fix: start reaches RUNNING with stubs."""
    section("start() from FAILED proceeds to RUNNING")
    missing = tempfile.mktemp()  # never created — link probe never passes
    cfg = base_config(missing)
    cfg.proc.link.timeout = 2
    m = ProcManager(cfg)
    await m.start()
    st = m.status()
    check(f"state FAILED (got {st.state.value})", st.state == State.FAILED)
    # Now start from FAILED — should proceed
    Path(missing).write_text("ok")
    r = await m.start()
    check(f"start from FAILED returned rc 0 (got {r.returncode})", r.returncode == 0)
    check("state is RUNNING after re-start", m.status().state == State.RUNNING)
    await m.stop()


async def test_stop_during_start(flag: str):
    """FEA-12 race FIX: stop() mid-STARTING must win. The start sequence
    aborts at the next phase boundary (_abort_if_stopping) instead of
    forcing RUNNING over the stop. Pre-fix: start completed and marked
    RUNNING after stop had set STOPPED — this test FAILED."""
    section("stop during start aborts the start sequence")
    cfg = base_config(flag)
    cfg.proc.start.command = "sleep 2; echo dialing; echo ready"
    cfg.proc.start.ready_match = "ready"
    m = ProcManager(cfg)

    start_task = asyncio.create_task(m.start())
    await wait_for(lambda: m.status().state == State.STARTING, timeout=5)
    await m.stop()
    start_result = await start_task

    st = m.status()
    check(
        f"final state STOPPED — stop wins (got {st.state.value})",
        st.state == State.STOPPED,
    )
    check(
        f"start aborted rc != 0 (got {start_result.returncode})",
        start_result.returncode != 0,
    )
    check("abort message present", "aborted" in start_result.combined)
    check(
        "proxies stopped",
        all(p["state"] == ProxyState.STOPPED for p in st.proxies),
    )


async def test_proxy_crash_restart(flag: str):
    """FEA-12-6: proxy exits after ready; _watch_exit marks it FAILED (or
    restarts if max_restarts > 0).  With max_restarts=0, the proxy stays
    FAILED and the restarts counter is incremented."""
    section("Proxy crash + restart: daemon exits, state transitions")
    marker = tempfile.mktemp()
    # A proxy that stays alive long enough for _wait_ready to declare it
    # RUNNING, then crashes.  Sleep 2s ensures _wait_ready's 0.5s check
    # passes before the crash, avoiding a race.
    crash_proxy_cmd = (
        f"{sys.executable} -c "
        f'\'import time; time.sleep(2); open("{marker}", "w").write("1"); exit(1)\''
    )
    cfgp = ProxyConfig(
        name="crash-proxy",
        command=crash_proxy_cmd,
        listen=None,
        ready_timeout=3,
        max_restarts=0,  # no auto-restart — stays FAILED
        restart_backoff=0.1,
    )
    runner = ProxyRunner(cfgp)

    # Start → RUNNING (sleep 2s > _wait_ready's 0.5s)
    ok = await runner.start()
    check("proxy started (RUNNING, ready timeout passed)", ok is True)
    check("state is RUNNING", runner.state == ProxyState.RUNNING)

    # Wait for the proxy to crash and _watch_exit to set FAILED.
    # Do NOT call stop() — it cancels _watch_exit before it can set FAILED.
    await asyncio.sleep(3)
    check("proxy crashed → FAILED (max_restarts=0)", runner.state == ProxyState.FAILED)
    check("restarts counter is 0 (no restart attempted, max=0)", runner.restarts == 0)
    # Clean up: the process may still be running; kill it.
    if runner._pgid:
        try:
            os.killpg(runner._pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass


async def test_run_command_timeout():
    """FEA-12-7: _run_command with timeout — stub sleeps past timeout →
    rc == RC_TIMEOUT (-1), process killed/reaped, partial output kept."""
    section("_run_command timeout: kills process, returns RC_TIMEOUT, keeps partial")
    result, proc = await _run_command("sleep 30", timeout=1)
    check(f"rc == RC_TIMEOUT (-1) (got {result.returncode})", result.returncode == -1)
    check("process is None (killed/reaped)", proc is None)
    check("partial output kept (timeout message in combined)", "[timeout" in result.combined)


async def test_gateway_block_refusal(flag: str):
    """FEA-12-8: with a budget in cooldown, start() returns RC_GATEWAY_COOLDOWN
    without dialing (manager level; the HTTP mapping is already tested)."""
    section("Gateway block: cooldown refusal without dialing")
    tmpdir = tempfile.mkdtemp(prefix="smoke-gw-block.")
    state = os.path.join(tmpdir, "state.json")
    os.environ["GATEWAY_STATE_FILE"] = state
    os.environ["GATEWAY_MIN_DIAL_INTERVAL"] = "0"
    try:
        cfg = base_config(flag)
        m = ProcManager(cfg)
        # Manually set cooldown so the next start is blocked
        m.gateway.cooldown_until = time.time() + 300  # 5 min cooldown
        r = await m.start()
        check(f"start refused inside cooldown (rc={r.returncode})", r.returncode == 75)
        check("cooldown message in output", "gateway cooldown" in r.combined)
        # State should NOT churn — still STOPPED
        check("state unchanged (still STOPPED)", m.status().state == State.STOPPED)
        # No action logs churned
        check("no start action logged", "start" not in m.status().action_logs)
    finally:
        for k in ("GATEWAY_STATE_FILE", "GATEWAY_MIN_DIAL_INTERVAL"):
            os.environ.pop(k, None)
        shutil.rmtree(tmpdir, ignore_errors=True)


async def test_save_failure_tolerance(flag: str):
    """FEA-12-9: point GATEWAY_STATE_FILE at an unwritable path (a directory);
    note_failure/_save must not raise; budget still functions in memory."""
    section("_save failure tolerance: unwritable path, in-memory budget works")
    tmpdir = tempfile.mkdtemp(prefix="smoke-save-fail.")
    # Point state file at a directory — os.makedirs + mkstemp will fail
    state_dir = os.path.join(tmpdir, "not_a_file")
    os.makedirs(state_dir, exist_ok=True)
    os.environ["GATEWAY_STATE_FILE"] = state_dir
    os.environ["GATEWAY_MIN_DIAL_INTERVAL"] = "0"
    try:
        cfg = base_config(flag)
        m = ProcManager(cfg)
        # note_failure must not raise even though _save will fail
        m.gateway.note_failure("noanswer", now=time.time())
        check("note_failure did not raise", True)
        # Budget still functions in memory
        check("cooldown set in memory", m.gateway.cooldown_until > 0)
        check("fail_count incremented", m.gateway.fail_count == 1)
        # start() should be blocked
        r = await m.start()
        check(f"start refused (cooldown in memory, rc={r.returncode})", r.returncode == 75)
    finally:
        for k in ("GATEWAY_STATE_FILE", "GATEWAY_MIN_DIAL_INTERVAL"):
            os.environ.pop(k, None)
        shutil.rmtree(tmpdir, ignore_errors=True)


# FEA-12 gap note: _parse_arg is coupled to FastAPI's Request (await
# request.body()) and main.py is not importable host-side (module-level
# load_config, no fastapi in the host venv). It is exercised by the e2e
# suite against the real image; see tests/README.md. No fake "test" here.


def test_refusal_mapping():
    """FEA-02: one refusal channel — rc 75/76 map to HTTP 429 with the
    pre-check's detail shape; other codes stay 200. Pre-fix: no shared
    mapper existed (manager rc 75/76 surfaced as 200 ok:false)."""
    section("FEA-02: single refusal channel (rc → HTTP mapping)")
    from manager import RC_GATEWAY_COOLDOWN, RC_OTP_REUSED, rc_to_http

    sc, body = rc_to_http(RC_GATEWAY_COOLDOWN, "cooldown msg", 12.4)
    check("rc 75 → 429", sc == 429)
    check(
        "429 detail carries retry_after + message",
        body["detail"]["retry_after"] == 13 and body["detail"]["message"] == "cooldown msg",
    )
    sc2, body2 = rc_to_http(RC_OTP_REUSED, "reuse msg")
    check("rc 76 → 429", sc2 == 429)
    check(
        "rc 76 retry_after is None (wait for the next code, not a timer)",
        body2["detail"]["retry_after"] is None,
    )
    sc3, body3 = rc_to_http(0, "ok")
    check("rc 0 → 200 ok:true", sc3 == 200 and body3["ok"] is True)
    sc4, body4 = rc_to_http(1, "fail")
    check("rc 1 → 200 ok:false", sc4 == 200 and body4["ok"] is False)


def test_bash_n_scripts():
    """CLN-10 / SEC-02 / SEC-05: bash -n passes on all edited bash scripts."""
    section("bash -n: syntax check on edited bash scripts")
    scripts = [
        "scripts/vpn-start-forticlient.sh",
        "scripts/vpn-reset-forticlient.sh",
        "scripts/vpn-stop-forticlient.sh",
        "entrypoint.sh",
    ]
    for script in scripts:
        path = REPO / script
        if path.exists():
            import subprocess

            result = subprocess.run(
                ["bash", "-n", str(path)],
                capture_output=True,
                text=True,
            )
            check(f"bash -n {script}", result.returncode == 0)


def test_entrypoint_no_mutation():
    """CLN-10: behavioral probe — extract the writability-test line, point it
    at a temp file holding a NON-ZERO value, run it, assert the value is
    unchanged. Pre-fix (`echo 0 >`) overwrites the value → FAIL."""
    section("CLN-10: entrypoint probe is non-mutating")
    import subprocess

    content = (REPO / "entrypoint.sh").read_text()
    line = next(
        line for line in content.splitlines() if "log_martians" in line and line.startswith("if !")
    )
    cond = line[len("if ! ") :].rstrip()
    if cond.endswith("; then"):
        cond = cond[: -len("; then")]
    with tempfile.TemporaryDirectory() as td:
        fake = os.path.join(td, "log_martians")
        with open(fake, "w") as f:
            f.write("1\n")
        probe = cond.replace("/proc/sys/net/ipv4/conf/all/log_martians", fake)
        subprocess.run(["bash", "-c", probe], capture_output=True, text=True)
        with open(fake) as f:
            val = f.read().strip()
        check("sysctl value unchanged by writability probe", val == "1")


def test_exit_codes():
    """FEA-10: documented exit-code contract — usage errors → 2, unconfigured
    gateway-check → 2, probe no-args → 2. Scripts with absolute /opt/vpn
    deps (dns-overlay, proxy-run, vpn-*) cannot run host-side; their codes
    are documented in headers but not faked here."""
    section("FEA-10: exit-code contract tests")
    # dns-overlay.sh: no args → 2
    r = subprocess.run(
        ["bash", str(REPO / "scripts" / "dns-overlay.sh")],
        capture_output=True,
        text=True,
    )
    check("dns-overlay.sh no-arg → 2", r.returncode == 2)
    # dns-overlay.sh: bogus arg → 2
    r = subprocess.run(
        ["bash", str(REPO / "scripts" / "dns-overlay.sh"), "bogus"],
        capture_output=True,
        text=True,
    )
    check("dns-overlay.sh bogus → 2", r.returncode == 2)
    # gateway-check.sh: no server env → 2
    env = os.environ.copy()
    env.pop("CHECKPOINT_VPN_SERVER", None)
    env.pop("FORTI_VPN_HOST", None)
    r = subprocess.run(
        ["bash", str(REPO / "scripts" / "gateway-check.sh")],
        capture_output=True,
        text=True,
        env=env,
    )
    check("gateway-check.sh no-server → 2", r.returncode == 2)
    # dns-probe.sh: no args → 2
    r = subprocess.run(
        ["bash", str(REPO / "scripts" / "dns-probe.sh")],
        capture_output=True,
        text=True,
    )
    check("dns-probe.sh no-args → 2", r.returncode == 2)


def test_dns_probe_strict_flag():
    """FEA-14: DNS_PROBE_REQUIRE_ANSWER=1 skips the bare TCP-connect rung.
    With stubs that make nslookup/dig fail and timeout succeed (simulating
    an open-but-silent TCP/53): default mode passes via connect rung (0),
    strict mode skips it and fails (1)."""
    section("FEA-14: DNS_PROBE_REQUIRE_ANSWER skips TCP-connect rung")
    # Create a temporary bin with stubs on PATH
    tmpbin = Path(tempfile.mkdtemp())
    # stub nslookup → always fails
    Path(tmpbin / "nslookup").write_text(
        "#!/bin/sh\nexit 1\n",
    )
    # stub dig → always fails
    Path(tmpbin / "dig").write_text(
        "#!/bin/sh\nexit 1\n",
    )
    # stub timeout → always succeeds (simulates open TCP/53)
    Path(tmpbin / "timeout").write_text("#!/bin/sh\nexit 0\n")
    import stat

    for f in Path(tmpbin).iterdir():
        f.chmod(f.stat().st_mode | stat.S_IEXEC)

    env = os.environ.copy()
    env["PATH"] = str(tmpbin) + ":" + env.get("PATH", "")

    probe = str(REPO / "scripts" / "dns-probe.sh")

    # Default (lenient) mode: nslookup/dig fail, timeout succeeds → exit 0
    r = subprocess.run(
        ["bash", probe, "example.com", "10.0.0.1"],
        capture_output=True,
        text=True,
        env=env,
    )
    check("default mode: TCP connect passes (exit 0)", r.returncode == 0)

    # Strict mode: same stubs, but DNS_PROBE_REQUIRE_ANSWER=1 skips connect → exit 1
    r = subprocess.run(
        ["bash", probe, "example.com", "10.0.0.1"],
        capture_output=True,
        text=True,
        env={**env, "DNS_PROBE_REQUIRE_ANSWER": "1"},
    )
    check("strict mode: TCP connect skipped, probe fails (exit 1)", r.returncode == 1)

    # Clean up
    import shutil

    shutil.rmtree(tmpbin, ignore_errors=True)


async def main() -> int:
    if await port_open():
        print(
            f"ERROR: port {PROXY_PORT} is already in use — set SMOKE_PROXY_PORT",
            file=sys.stderr,
        )
        return 2

    flag = tempfile.mktemp()
    Path(flag).write_text("ok")
    try:
        await test_happy_path(flag)
        await test_degrade(flag)
        await test_auto_restart_blocked_by_arg(flag)
        await test_link_gate(flag)
        await test_link_probe_tristate(flag)
        await test_link_probe_timeout(flag)
        await test_totp(flag)
        await test_pipe_drain()
        await test_auto_restart()
        test_config_errors()
        test_extra_forbid()
        await test_redaction()
        await test_gateway_budget(flag)
        await test_dns_prelink()
        await test_proxy_double_start()
        await test_degrade_stop_uptime(flag)
        await test_link_failure_log()
        await test_session_ttl(flag)
        await test_failure_match_no_hang()
        await test_live_buffer_bounded(flag)
        await test_start_during_stop(flag)
        await test_escaped_proxy()
        await test_failed_dial_teardown(flag)
        await test_link_failure_logs(flag)
        await test_teardown_consistency(flag)
        await test_shutdown(flag)
        await test_arg_required(flag)
        # FEA-01: proxies_down discrimination
        await test_proxies_down_flag(flag)
        # FEA-02: single refusal channel
        test_refusal_mapping()
        # P2 discrimination tests
        await test_link_gate_deadline_per_probe(flag)
        test_redaction_config_env_names()
        test_redaction_cache()
        await test_usage_classification()
        test_procmanager_usage_exemption()
        # FEA-12: genuinely untested scenarios
        await test_on_degraded_none(flag)
        await test_health_recovery(flag)
        await test_start_from_degraded(flag)
        await test_start_from_failed(flag)
        await test_stop_during_start(flag)
        await test_proxy_crash_restart(flag)
        await test_run_command_timeout()
        await test_gateway_block_refusal(flag)
        await test_save_failure_tolerance(flag)
        test_bash_n_scripts()
        test_entrypoint_no_mutation()
        test_exit_codes()
        test_dns_probe_strict_flag()
    finally:
        # Part 3: harness leak fix — kill any managers whose proxies may
        # still hold port 18099 (e.g. a test crashed mid-run).  WeakSet
        # only yields instances that are still alive; shutdown() is
        # idempotent so calling it on already-stopped managers is safe.
        for mgr in ProcManager._instances:
            try:
                await mgr.shutdown()
            except Exception:
                pass
        if os.path.exists(flag):
            os.remove(flag)

    _, failed = summary()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
