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
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "procwatch"))

from config import AppConfig                      # noqa: E402
from manager import ProcManager, ProxyState, State, redact   # noqa: E402

PROXY_PORT = int(os.environ.get("SMOKE_PROXY_PORT", "18099"))

_results: list[bool] = []


def check(label: str, cond) -> bool:
    ok = bool(cond)
    _results.append(ok)
    print(f"  {'PASS' if ok else 'FAIL'}  {label}")
    return ok


def section(title: str):
    print(f"\n== {title} ==")


async def port_open(port: int = PROXY_PORT) -> bool:
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", port), timeout=1)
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
            "start": {"command": "echo dialing; echo ready", "timeout": 5,
                      "ready_match": "ready", "failure_match": "ERROR:"},
            "stop": {"command": "echo stopped", "timeout": 5},
            "link": {"iface": "stub0", "timeout": 6, "probe_interval": 0.5,
                     "ready_probes": [f"test -f {link_flag}"]},
            "health": {"command": health_cmd, "interval": 1,
                       "consecutive_failures": 2, "on_degraded": "reset", **health},
        },
        "proxies": [{
            "name": "stub-proxy",
            "command": f"{sys.executable} -m http.server {PROXY_PORT} --bind 127.0.0.1",
            "listen": PROXY_PORT,
            "ready_timeout": 8,
        }],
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
    check(f"proxy RUNNING (got {st.proxies[0]['state']})",
          st.proxies[0]["state"] == ProxyState.RUNNING)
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
    check("no unattended re-dial when an arg is required", st.auto_restarts == 0)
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


async def test_totp(flag: str):
    section("TOTP: the OTP is derived from a seed")
    os.environ["SMOKE_TOTP"] = "JBSWY3DPEHPK3PXP"
    cfg = base_config(flag)
    cfg.proc.start.arg_env = "SMOKE_ARG"
    cfg.proc.start.totp_secret_env = "SMOKE_TOTP"
    m = ProcManager(cfg)
    code = m._resolve_arg(None)
    check(f"generated a 6-digit code ({code})",
          code and len(code) == 6 and code.isdigit())
    check("unattended re-dial possible with a seed", m._can_auto_start())
    del os.environ["SMOKE_TOTP"]
    check("and impossible without one", not m._can_auto_start())


async def test_pipe_drain():
    section("long-running client writing >64K past ready_match is not blocked")
    marker = tempfile.mktemp()
    script = ("echo 'Tunnel is up'; "
              "for i in $(seq 1 4000); do echo 'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'; done; "
              f"touch {marker}; sleep 30")
    m = ProcManager(AppConfig(**{
        "proc": {
            "name": "drain-test",
            "start": {"command": script, "timeout": -1, "ready_match": "Tunnel is up"},
            "stop": {"command": "true", "timeout": 5},
            "health": {"command": "true", "interval": 30},
            "link": {"ready_probes": []},
        },
        "proxies": [],
    }))
    await m.start()
    check("state RUNNING", m.status().state == State.RUNNING)
    wrote = await wait_for(lambda: os.path.exists(marker))
    check("client wrote 160K+ without blocking on a full pipe", wrote)
    check(f"tail captured and capped ({len(m.output_tail())} lines)",
          len(m.output_tail()) == 500)
    await m.stop()
    if os.path.exists(marker):
        os.remove(marker)


async def test_auto_restart():
    section("auto-restart: unattended re-dial when no arg is needed")
    marker = tempfile.mktemp()
    m = ProcManager(AppConfig(**{
        "proc": {
            "name": "auto-test",
            "reset": {"command": "echo reset", "timeout": 5},
            "start": {"command": "echo ready", "timeout": 5, "ready_match": "ready"},
            "stop": {"command": "true", "timeout": 5},
            "health": {"command": f"test -f {marker}", "interval": 1,
                       "consecutive_failures": 1, "on_degraded": "reset",
                       "auto_restart": True, "auto_restart_backoff": 1,
                       "max_auto_restarts": 2},
            "link": {"ready_probes": []},
        },
        "proxies": [],
    }))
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
    check(f"scheduled an auto re-dial (n={m.status().auto_restarts})",
          m.status().auto_restarts >= 1)
    Path(marker).write_text("ok")
    check("recovered to RUNNING unattended",
          await wait_for(lambda: m.status().state == State.RUNNING, timeout=10))
    await m.stop()
    check("auto-restart counter cleared after recovery", m.status().auto_restarts == 0)
    if os.path.exists(marker):
        os.remove(marker)


async def test_redaction():
    section("secrets are redacted from captured output")
    os.environ["FORTI_VPN_PASSWORD"] = "sup3rsecret"
    check("password masked", "sup3rsecret" not in redact("user typed sup3rsecret here"))
    del os.environ["FORTI_VPN_PASSWORD"]


async def main() -> int:
    if await port_open():
        print(f"ERROR: port {PROXY_PORT} is already in use — set SMOKE_PROXY_PORT",
              file=sys.stderr)
        return 2

    flag = tempfile.mktemp()
    Path(flag).write_text("ok")
    try:
        await test_happy_path(flag)
        await test_degrade(flag)
        await test_link_gate(flag)
        await test_totp(flag)
        await test_pipe_drain()
        await test_auto_restart()
        await test_redaction()
    finally:
        if os.path.exists(flag):
            os.remove(flag)

    failed = _results.count(False)
    print(f"\n{len(_results) - failed}/{len(_results)} checks passed"
          f"{'' if not failed else f' — {failed} FAILED'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
