"""Gateway contact budget — the single choke point for dial attempts.

The corporate Check Point gateway runs anti-DDoS protection that counts
connection attempts per source IP; roughly 4 full dials per minute is the
observed ceiling. Worse, a snx-rs daemon stuck in a connect retry keeps
generating gateway contacts long AFTER the client scripts gave up — so the
pacing must be enforced state, not intention.

This module owns that state:

  * a minimum spacing between dials (default 15s = the 4/min cap),
  * an escalating cooldown after failed dials, driven by the failure class
    (see classify_start_output), NOT by retry hopefulness,
  * an OTP-reuse guard: one code may answer one challenge; sending the same
    stale code again is an authentication FAILURE, which trips account
    lockout — a bigger problem than the rate limit.
  * persistence to a wall-clock state file, because the manual recovery for
    the stuck daemon is `docker compose restart`, and that must not also
    wipe the cooldown that protects us from the block that caused it.

Enabled only when GATEWAY_STATE_FILE is set (entrypoint sets it for the
checkpoint profile). Untested stub VPNs and the forticlient profile run with
the governor off.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import tempfile
import time
from dataclasses import dataclass, field
from typing import Optional, TypedDict

# Failure classes reported by vpn-start-checkpoint.sh as "ERROR: [class] ...".
# Names double as the API/UI vocabulary.
CLASS_OK = "ok"
CLASS_IPC = "ipc"  # daemon did not answer — recovered locally,
# cost ZERO gateway contacts, may have been
# the stuck daemon hammering the gateway
CLASS_AUTH = "auth"  # gateway answered and rejected us — account
# lockout counter, not the DDoS one
CLASS_NOANSWER = "noanswer"  # gateway silent (TLS never completed) —
# the classic look of a rate-limit block
CLASS_LINK = "link"  # gateway accepted the session but the tunnel never
# became usable — escalate, but it is more often local than a block
CLASS_CLIENT = "client"  # snxctl itself errored in an unknown way

CLASS_USAGE = "usage"  # operator supplied wrong input — exempt from cooldown

# ── response TypedDicts ────────────────────────────────────────────────────────


class GatewaySnapshotDict(TypedDict):
    blocked_for: float
    min_dial_interval: float
    fail_count: int
    last_class: str
    daemon_suspect: bool


_CLASSES = (
    CLASS_IPC,
    CLASS_AUTH,
    CLASS_NOANSWER,
    CLASS_LINK,
    CLASS_CLIENT,
    CLASS_USAGE,
)
_CLASS_RE = re.compile(r"ERROR:\s*\[(\w+)\]")


def classify_start_output(text: str) -> str:
    """Map dial output to a failure class. Unmarked failures are 'client'."""
    if not text:
        return CLASS_CLIENT
    for m in _CLASS_RE.finditer(text):
        if m.group(1) in _CLASSES:
            return m.group(1)
    return CLASS_CLIENT


@dataclass
class BudgetConfig:
    min_dial_interval: float = 15.0  # 4 dials/min ceiling, with margin
    cooldown_base: float = 60.0  # first failure cooldown
    cooldown_max: float = 900.0  # backoff cap
    cooldown_factor: float = 2.0  # exponential step
    jitter: float = 0.10  # ±10% — never let retries be periodic
    otp_reuse_window: float = 90.0  # a human code may not be resubmitted
    ipc_cooldown: float = 30.0  # session-expiry pacing, not punishment
    state_file: str = ""

    @staticmethod
    def from_env() -> "BudgetConfig":
        def num(name: str, default: float) -> float:
            raw = os.environ.get(name, "").strip()
            try:
                return float(raw) if raw else default
            except ValueError:
                return default

        cfg = BudgetConfig(
            min_dial_interval=num("GATEWAY_MIN_DIAL_INTERVAL", 15.0),
            cooldown_base=num("GATEWAY_COOLDOWN_BASE", 60.0),
            cooldown_max=num("GATEWAY_COOLDOWN_MAX", 900.0),
            cooldown_factor=num("GATEWAY_COOLDOWN_FACTOR", 2.0),
            jitter=num("GATEWAY_JITTER", 0.10),
            otp_reuse_window=num("GATEWAY_OTP_REUSE_WINDOW", 90.0),
            ipc_cooldown=num("GATEWAY_IPC_COOLDOWN", 30.0),
            state_file=os.environ.get("GATEWAY_STATE_FILE", "").strip(),
        )

        # Validate numeric ranges — non-numeric garbage keeps the default,
        # but out-of-range values fail fast with a clear message.
        def _check(
            name: str,
            value: float,
            lo: float,
            hi: float | None,
            strict_lo: bool = False,
        ) -> None:
            if strict_lo and value <= lo:
                raise ValueError(f"{name}: {value} must be > {lo}")
            elif not strict_lo and value < lo:
                raise ValueError(f"{name}: {value} is below minimum {lo}")
            if hi is not None and value > hi:
                raise ValueError(f"{name}: {value} exceeds maximum {hi}")

        _check("GATEWAY_MIN_DIAL_INTERVAL", cfg.min_dial_interval, 0, None)
        _check("GATEWAY_COOLDOWN_BASE", cfg.cooldown_base, 0, None, strict_lo=True)
        if cfg.cooldown_max < cfg.cooldown_base:
            raise ValueError(
                f"GATEWAY_COOLDOWN_MAX ({cfg.cooldown_max}) "
                f"must be >= GATEWAY_COOLDOWN_BASE ({cfg.cooldown_base})"
            )
        _check("GATEWAY_COOLDOWN_FACTOR", cfg.cooldown_factor, 1, None)
        _check("GATEWAY_JITTER", cfg.jitter, 0, 1)
        _check("GATEWAY_OTP_REUSE_WINDOW", cfg.otp_reuse_window, 0, None, strict_lo=True)
        _check("GATEWAY_IPC_COOLDOWN", cfg.ipc_cooldown, 0, None)

        return cfg


@dataclass
class GatewayBudget:
    cfg: BudgetConfig
    rng: "random.Random" = field(default_factory=random.Random)
    last_dial_at: float = 0.0  # wall clock
    cooldown_until: float = 0.0  # wall clock
    fail_count: int = 0  # gateway-visible failures (not ipc)
    last_class: str = ""
    daemon_suspect: bool = False  # last IPC said the daemon was stuck
    _last_arg_hash: str = ""
    _last_arg_at: float = 0.0

    # ── construction / persistence ──────────────────────────────────────────

    @classmethod
    def from_env(cls) -> "GatewayBudget":
        cfg = BudgetConfig.from_env()
        b = cls(cfg=cfg)
        b._load()
        return b

    @staticmethod
    def enabled() -> bool:
        return bool(os.environ.get("GATEWAY_STATE_FILE", "").strip())

    def _load(self) -> None:
        try:
            with open(self.cfg.state_file) as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return  # missing/corrupt → clean slate
        self.last_dial_at = float(raw.get("last_dial_at", 0.0))
        self.cooldown_until = float(raw.get("cooldown_until", 0.0))
        self.fail_count = int(raw.get("fail_count", 0))
        self.last_class = str(raw.get("last_class", ""))
        self.daemon_suspect = bool(raw.get("daemon_suspect", False))
        self._last_arg_hash = str(raw.get("last_arg_hash", ""))
        self._last_arg_at = float(raw.get("last_arg_at", 0.0))

    def _save(self) -> None:
        """Write budget state to disk (atomic via temp+rename).

        Called from sync methods (note_dial_started, note_failure, note_success,
        note_arg) on the dial path.  The file is small (~200 bytes), there is
        only one user, and the caller already holds the asyncio lock — so a
        blocking open/write/replace is acceptable.  Threading this through
        as async would add complexity without measurable benefit.
        """
        data = {
            "last_dial_at": self.last_dial_at,
            "cooldown_until": self.cooldown_until,
            "fail_count": self.fail_count,
            "last_class": self.last_class,
            "daemon_suspect": self.daemon_suspect,
            "last_arg_hash": self._last_arg_hash,
            "last_arg_at": self._last_arg_at,
        }
        path = self.cfg.state_file
        directory = os.path.dirname(path) or "."
        try:
            os.makedirs(directory, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".gwstate.")
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(data, f)
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)  # atomic: a killed writer leaves
            except BaseException:  # the previous file intact
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except OSError:
            # State persistence is degraded, not fatal: in-memory budget still
            # applies for this process lifetime.
            pass

    # ── dial pacing ─────────────────────────────────────────────────────────

    def blocked_seconds(self, now: Optional[float] = None) -> float:
        """Seconds until the next dial is allowed. 0 = dial now."""
        now = time.time() if now is None else now
        spacing = (
            self.cfg.min_dial_interval - (now - self.last_dial_at) if self.last_dial_at > 0 else 0.0
        )
        cooldown = self.cooldown_until - now
        return max(0.0, spacing, cooldown)

    def note_dial_started(self, now: Optional[float] = None) -> None:
        self.last_dial_at = time.time() if now is None else now
        self._save()

    def note_failure(self, klass: str, now: Optional[float] = None) -> float:
        """Record a failed dial; return the cooldown seconds imposed."""
        now = time.time() if now is None else now
        self.last_class = klass
        if klass == CLASS_IPC:
            # No gateway CONTACT happened, so this is not rate-limit
            # punishment. But recovering a wedged daemon means killing it,
            # and a killed daemon LEAKS its gateway-side tunnel session
            # until Check Point expires it server-side — and a full session
            # pool looks exactly like "auth OK, tunnel dies". A flat,
            # non-escalating pause gives expiry a chance before the redial.
            self.daemon_suspect = True
            if self.cfg.ipc_cooldown > 0:
                self.cooldown_until = now + self.cfg.ipc_cooldown
            self._save()
            return self.cfg.ipc_cooldown
        self.daemon_suspect = False
        self.fail_count += 1
        steps = self.fail_count - 1
        if klass in (CLASS_NOANSWER, CLASS_CLIENT, CLASS_LINK):
            delay = self.cfg.cooldown_base * (self.cfg.cooldown_factor**steps)
        elif klass == CLASS_AUTH:
            delay = self.cfg.cooldown_base * 2  # flat: lockout risk
        else:
            delay = self.cfg.cooldown_base
        delay = min(delay, self.cfg.cooldown_max)
        delay *= 1.0 + self.rng.uniform(-self.cfg.jitter, self.cfg.jitter)
        self.cooldown_until = now + delay
        self._save()
        return delay

    def note_success(self, now: Optional[float] = None) -> None:
        self.fail_count = 0
        self.daemon_suspect = False
        self.cooldown_until = 0.0
        self.last_class = CLASS_OK
        self._save()

    # ── OTP reuse guard ─────────────────────────────────────────────────────

    def arg_reused(self, arg: str, now: Optional[float] = None) -> bool:
        """True if this exact human-supplied code was already submitted inside
        the reuse window. Only the hash is stored — never the code itself."""
        now = time.time() if now is None else now
        digest = hashlib.sha256(arg.encode()).hexdigest()
        return self._last_arg_hash == digest and now - self._last_arg_at < self.cfg.otp_reuse_window

    def note_arg(self, arg: str, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        self._last_arg_hash = hashlib.sha256(arg.encode()).hexdigest()
        self._last_arg_at = now
        self._save()

    # ── reporting ───────────────────────────────────────────────────────────

    def snapshot(self, now: Optional[float] = None) -> GatewaySnapshotDict:
        now = time.time() if now is None else now
        return {
            "blocked_for": round(self.blocked_seconds(now), 1),
            "min_dial_interval": self.cfg.min_dial_interval,
            "fail_count": self.fail_count,
            "last_class": self.last_class,
            "daemon_suspect": self.daemon_suspect,
        }
