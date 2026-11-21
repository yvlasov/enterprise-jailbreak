from __future__ import annotations
import os
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from typing import Literal, Optional


class ResetConfig(BaseModel):
    """Idempotent teardown run before every start — the 'clean page' guarantee."""

    model_config = ConfigDict(extra="forbid")
    command: str
    timeout: int = 30


class StartConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    command: str
    arg_env: Optional[str] = None  # env var name to inject user-supplied arg
    arg_required: bool = False  # UI refuses to start with an empty arg
    totp_secret_env: Optional[str] = (
        None  # env var holding a TOTP seed; arg generated from it
    )
    timeout: int = 30  # seconds to wait for ready/failure signal
    ready_match: Optional[str] = None  # stdout/stderr substring → link probes
    failure_match: Optional[str] = None  # stdout/stderr substring → FAILED


class StopConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    command: str
    timeout: int = 10


class LinkConfig(BaseModel):
    """Gate between 'VPN client says it connected' and 'the tunnel is actually usable'."""

    model_config = ConfigDict(extra="forbid")
    timeout: int = 60  # seconds to wait for all probes to pass
    probe_interval: float = 2.0
    probe_timeout: int = 10  # per-probe cap; set >= probe worst case
    ready_probes: list[str] = Field(default_factory=list)


class HealthConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    command: str  # e.g. "ping -c 1 -W 2 10.0.0.1"
    interval: int = 30  # seconds between checks
    success_exit_code: int = 0
    success_string: Optional[str] = None  # must appear in output to pass
    failure_string: Optional[str] = None  # if present in output → fail
    consecutive_failures: int = 3  # failures before DEGRADED
    session_ttl: int = 0  # 0 = disabled; seconds until auto-stop
    on_healthy: Optional[str] = None  # run when health turns OK, before proxies start
    on_degraded: Literal["reset", "stop", "none"] = "reset"
    auto_restart: bool = False  # re-dial unattended (needs no arg, or a TOTP seed)
    auto_restart_backoff: int = 60
    max_auto_restarts: int = 0  # 0 = unlimited


class ProxyConfig(BaseModel):
    """A daemon that may only run while the VPN is RUNNING."""

    model_config = ConfigDict(extra="forbid")
    name: str
    command: str
    listen: Optional[int] = None  # TCP port to probe for readiness
    listen_host: str = "127.0.0.1"
    ready_timeout: float = 10.0
    max_restarts: int = 3  # crash-restarts while VPN stays healthy
    restart_backoff: float = 2.0


class ProcConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    start: StartConfig
    stop: StopConfig
    health: HealthConfig
    reset: Optional[ResetConfig] = None
    link: LinkConfig = Field(default_factory=LinkConfig)


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proc: ProcConfig
    proxies: list[ProxyConfig] = Field(default_factory=list)
    host: str = "0.0.0.0"
    port: int = 8080
    log_level: str = "info"


def load_config(path: Optional[str] = None) -> AppConfig:
    """BUG-23: any config failure is a readable fatal line naming the path,
    not an import-time traceback."""
    path = path or os.environ.get("PROCWATCH_CONFIG", "/etc/procwatch/config.yaml")
    try:
        with open(path) as f:
            raw = yaml.safe_load(f)
    except OSError as e:
        raise SystemExit(f"ProcWatch: cannot load config {path}: {e}") from None
    except yaml.YAMLError as e:
        reason = " ".join(str(e).split())
        raise SystemExit(
            f"ProcWatch: cannot load config {path}: malformed YAML ({reason})"
        ) from None
    if not isinstance(raw, dict):
        got = "empty document" if raw is None else f"{type(raw).__name__} document"
        raise SystemExit(
            f"ProcWatch: cannot load config {path}: expected a YAML mapping, got {got}"
        )
    try:
        return AppConfig(**raw)
    except ValidationError as e:
        detail = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
            for err in e.errors()
        )
        raise SystemExit(
            f"ProcWatch: cannot load config {path}: invalid schema: {detail}"
        ) from None
