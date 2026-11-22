from __future__ import annotations
import logging
import time
from contextlib import asynccontextmanager
from typing import Optional

import json
import os
from urllib.parse import parse_qs
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel

from config import load_config
from manager import ProcManager, State, rc_to_http

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("procwatch")

# ── mtime-aware file cache (FEA-15) ──────────────────────────────────────────

_file_cache: dict[str, tuple[float, str]] = {}


def _file_cache_read(path: str) -> tuple[bool, str]:
    """Return (hit, content) using mtime as cache key.

    Files are bind-mountable (e.g. /config/proxy.pac, templates/index.html);
    when the mount changes the mtime, the cache is invalidated.  A 404 is
    returned when the path does not exist — the cache never stores a miss.
    """
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return False, ""
    cached = _file_cache.get(path)
    if cached is not None and cached[0] == mtime:
        return True, cached[1]
    try:
        with open(path) as f:
            content = f.read()
    except OSError:
        return False, ""
    _file_cache[path] = (mtime, content)
    return True, content


cfg = load_config()
manager = ProcManager(cfg)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("ProcWatch starting — proc: %s", cfg.proc.name)
    yield
    logger.info("ProcWatch shutting down")
    await manager.shutdown()


app = FastAPI(title="ProcWatch", lifespan=lifespan)


# ── request/response models ──────────────────────────────────────────────────


class ActionResponse(BaseModel):
    ok: bool
    returncode: int
    output: str


class StatusResponse(BaseModel):
    name: str
    state: str
    uptime: Optional[float]
    uptime_human: Optional[str]
    ttl_remaining: Optional[float]
    last_health_check_ago: Optional[float]
    last_health_ok: bool
    consecutive_failures: int
    proxies_down: bool
    action_logs: dict
    proxies: list[dict]
    link_probes: list[dict]
    auto_restarts: int
    arg_required: bool
    gateway: Optional[dict] = None


# ── helpers ──────────────────────────────────────────────────────────────────


async def _parse_arg(request: Request) -> Optional[str]:
    """Accept the OTP however a CLI user is likely to send it.

    `curl -d '{"arg":"123456"}'` without an explicit Content-Type is sent as
    form-urlencoded, which a JSON-only body model rejects with a confusing
    validation error. All three of these work:

        -H 'Content-Type: application/json' -d '{"arg": "123456"}'
        -d '{"arg": "123456"}'      # JSON body, wrong/absent content-type
        -d 'arg=123456'             # form-encoded
        -d '123456'                 # bare token
    """
    raw = (await request.body()).decode(errors="replace").strip()
    if not raw:
        return None

    if raw.startswith("{"):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as e:
            raise HTTPException(status_code=400, detail=f"body is not valid JSON: {e}")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="JSON body must be an object")
        arg = payload.get("arg")
        return str(arg) if arg is not None else None

    if raw.startswith("arg="):
        values = parse_qs(raw).get("arg")
        return values[0] if values else None

    return raw


# ── response helpers ──────────────────────────────────────────────────────────


def _fmt_uptime(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def _build_status() -> StatusResponse:
    st = manager.status()
    uptime_human = _fmt_uptime(st.uptime) if st.uptime is not None else None
    last_ago = None
    if st.last_health_check:
        last_ago = round(time.time() - st.last_health_check, 1)
    return StatusResponse(
        name=cfg.proc.name,
        state=st.state.value,
        uptime=round(st.uptime, 1) if st.uptime is not None else None,
        uptime_human=uptime_human,
        ttl_remaining=round(st.ttl_remaining, 1) if st.ttl_remaining is not None else None,
        last_health_check_ago=last_ago,
        last_health_ok=st.last_health_ok,
        consecutive_failures=st.consecutive_failures,
        proxies_down=st.proxies_down,
        action_logs=st.action_logs,
        proxies=st.proxies,
        link_probes=st.link_probes,
        auto_restarts=st.auto_restarts,
        arg_required=cfg.proc.start.arg_required,
        gateway=manager.gateway.snapshot() if manager.gateway else None,
    )


def _gateway_dial_guard() -> None:
    """A dial inside the cooldown is what got the source IP blocked in the
    first place — answer it at the API with a machine-readable retry_after."""
    rem = manager.gateway_blocked()
    if rem > 0:
        raise HTTPException(
            status_code=429,
            detail={
                "message": "gateway cooldown: the corporate gateway "
                "rate-limits dial attempts per source IP",
                "retry_after": int(rem) + 1,
            },
        )


# ── endpoints ────────────────────────────────────────────────────────────────


@app.post("/start", response_model=ActionResponse)
async def start(request: Request):
    _gateway_dial_guard()
    result = await manager.start(arg=await _parse_arg(request))
    status_code, body = rc_to_http(result.returncode, result.combined, manager.gateway_blocked())
    if status_code == 429:
        raise HTTPException(status_code=429, detail=body["detail"])
    return ActionResponse(
        ok=result.returncode == 0,
        returncode=result.returncode,
        output=result.combined,
    )


@app.post("/stop", response_model=ActionResponse)
async def stop():
    result = await manager.stop()
    return ActionResponse(
        ok=result.returncode == 0,
        returncode=result.returncode,
        output=result.combined,
    )


@app.post("/restart", response_model=ActionResponse)
async def restart(request: Request):
    _gateway_dial_guard()
    result = await manager.restart(arg=await _parse_arg(request))
    status_code, body = rc_to_http(result.returncode, result.combined, manager.gateway_blocked())
    if status_code == 429:
        raise HTTPException(status_code=429, detail=body["detail"])
    return ActionResponse(
        ok=result.returncode == 0,
        returncode=result.returncode,
        output=result.combined,
    )


@app.get("/status", response_model=StatusResponse)
async def status():
    await manager.proxies.refresh_probes()
    return _build_status()


@app.get("/health")
async def health():
    """Service readiness: the tunnel is up AND every proxy is accepting connections."""
    st = manager.status()
    if st.state != State.RUNNING:
        raise HTTPException(status_code=503, detail=st.state.value)
    if not await manager.proxies_healthy():
        down = [p["name"] for p in st.proxies if p["state"] != "RUNNING"]
        raise HTTPException(status_code=503, detail=f"proxies not listening: {down}")
    return {"status": "ok", "proxies": [p["name"] for p in st.proxies]}


@app.get("/alive")
async def alive():
    """Container liveness — ProcWatch itself is serving. Independent of VPN state."""
    return {
        "status": "ok",
        "proc": cfg.proc.name,
        "state": manager.status().state.value,
    }


@app.get("/proxies")
async def proxies():
    await manager.proxies.refresh_probes()
    return {"proxies": manager.status().proxies}


@app.post("/proxies/{name}/restart")
async def restart_proxy(name: str):
    """Kill a proxy and bring it straight back — the UI's proxy button."""
    runner = manager.proxies.get(name)
    if runner is None:
        raise HTTPException(
            status_code=404,
            detail=f"no such proxy: {name} (have {manager.proxies.names()})",
        )
    if manager.status().state != State.RUNNING:
        raise HTTPException(status_code=409, detail="proxies only run while the VPN is RUNNING")
    ok = await runner.restart()
    st = runner.status()
    if not ok:
        raise HTTPException(
            status_code=500, detail=f"{name} did not come back: {st.get('last_error')}"
        )
    return {"ok": True, "proxy": st}


@app.get("/output/tail")
async def output_tail():
    """Recent output from the long-running VPN client, after the ready match."""
    return {"lines": manager.output_tail()}


@app.get("/output/stream")
async def output_stream():
    async def generate():
        async for line in manager.stream_live_output():
            yield f"data: {json.dumps(line)}\n\n"
        yield 'data: "[DONE]"\n\n'

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/proxy.pac")
async def proxy_pac():
    pac_path = "/config/proxy.pac"
    if not os.path.isfile(pac_path):
        raise HTTPException(status_code=404, detail="proxy.pac not found")
    hit, content = _file_cache_read(pac_path)
    return Response(content=content, media_type="application/x-ns-proxy-autoconfig")


@app.get("/", response_class=HTMLResponse)
async def ui():
    hit, content = _file_cache_read("templates/index.html")
    return content


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host=cfg.host,
        port=cfg.port,
        log_level=cfg.log_level,
    )
