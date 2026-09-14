from __future__ import annotations
import os
import yaml
from pydantic import BaseModel, Field
from typing import Literal, Optional


class ResetConfig(BaseModel):
    """Idempotent teardown run before every start — the 'clean page' guarantee."""
    command: str
    timeout: int = 30


class StartConfig(BaseModel):
    command: str
    arg_env: Optional[str] = None          # env var name to inject user-supplied arg
    arg_required: bool = False             # UI refuses to start with an empty arg
    totp_secret_env: Optional[str] = None  # env var holding a TOTP seed; arg generated from it
    timeout: int = 30                       # seconds to wait for ready/failure signal
    ready_match: Optional[str] = None      # stdout/stderr substring → link probes
    failure_match: Optional[str] = None    # stdout/stderr substring → FAILED


class StopConfig(BaseModel):
    command: str
    timeout: int = 10


class LinkConfig(BaseModel):
    """Gate between 'VPN client says it connected' and 'the tunnel is actually usable'."""
    iface: Optional[str] = None
    timeout: int = 60                       # seconds to wait for all probes to pass
    probe_interval: float = 2.0
    ready_probes: list[str] = Field(default_factory=list)


class HealthConfig(BaseModel):
    command: str                            # e.g. "ping -c 1 -W 2 10.0.0.1"
    interval: int = 30                      # seconds between checks
    success_exit_code: int = 0
    success_string: Optional[str] = None   # must appear in output to pass
    failure_string: Optional[str] = None   # if present in output → fail
    consecutive_failures: int = 3          # failures before DEGRADED
    session_ttl: int = 0                   # 0 = disabled; seconds until auto-stop
    on_degraded: Literal["reset", "stop", "none"] = "reset"
    auto_restart: bool = False             # re-dial unattended (needs no arg, or a TOTP seed)
    auto_restart_backoff: int = 60
    max_auto_restarts: int = 0             # 0 = unlimited


class ProxyConfig(BaseModel):
    """A daemon that may only run while the VPN is RUNNING."""
    name: str
    command: str
    listen: Optional[int] = None           # TCP port to probe for readiness
    listen_host: str = "127.0.0.1"
    ready_timeout: float = 10.0
    max_restarts: int = 3                  # crash-restarts while VPN stays healthy
    restart_backoff: float = 2.0


class ProcConfig(BaseModel):
    name: str
    start: StartConfig
    stop: StopConfig
    health: HealthConfig
    reset: Optional[ResetConfig] = None
    link: LinkConfig = Field(default_factory=LinkConfig)


class AppConfig(BaseModel):
    proc: ProcConfig
    proxies: list[ProxyConfig] = Field(default_factory=list)
    host: str = "0.0.0.0"
    port: int = 8080
    log_level: str = "info"


def load_config(path: Optional[str] = None) -> AppConfig:
    path = path or os.environ.get("PROCWATCH_CONFIG", "/etc/procwatch/config.yaml")
    with open(path) as f:
        raw = yaml.safe_load(f)
    return AppConfig(**raw)
