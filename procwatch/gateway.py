"""Dial failure classes and the OTP reuse guard.

Every connect needs a fresh human 2FA code, so nothing re-dials on its own
and there is no retry storm to pace (docs/state-machine.md). What remains:

  * failure classes — vpn-start-checkpoint.sh reports "ERROR: [class] ...";
    the class becomes the FAILED state's last_error for the UI/API;
  * the OTP reuse guard — one code answers one challenge. Re-sending a code
    that was already submitted is an authentication FAILURE at the gateway,
    and those feed account lockout.

The guard is on when OTP_REUSE_WINDOW (seconds) is set; the entrypoint sets
it for the checkpoint profile. In memory only — only a hash is kept.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from typing import Optional

CLASS_IPC = "ipc"  # daemon did not answer snxctl — wedged, restarted locally
CLASS_AUTH = "auth"  # gateway answered and rejected the credentials
CLASS_NOANSWER = "noanswer"  # no prompt / no confirmation in time
CLASS_LINK = "link"  # session accepted, tunnel never became usable
CLASS_CLIENT = "client"  # snxctl itself errored in an unknown way
CLASS_USAGE = "usage"  # operator supplied wrong input
CLASS_HEALTH = "health"  # tunnel was up, then stopped passing health checks
CLASS_LOST = "lost"  # the VPN client process exited while connected

_CLASSES = (CLASS_IPC, CLASS_AUTH, CLASS_NOANSWER, CLASS_LINK, CLASS_CLIENT, CLASS_USAGE)
_CLASS_RE = re.compile(r"ERROR:\s*\[(\w+)\]")


def classify_start_output(text: str) -> str:
    """Map dial output to a failure class. Unmarked failures are 'client'."""
    if not text:
        return CLASS_CLIENT
    for m in _CLASS_RE.finditer(text):
        if m.group(1) in _CLASSES:
            return m.group(1)
    return CLASS_CLIENT


class OtpGuard:
    """Rejects a code that was already submitted inside the reuse window."""

    def __init__(self, window: float):
        if window <= 0:
            raise ValueError(f"OTP_REUSE_WINDOW: {window} must be > 0")
        self.window = window
        self._last_hash = ""
        self._last_at = 0.0

    @staticmethod
    def from_env() -> Optional["OtpGuard"]:
        raw = os.environ.get("OTP_REUSE_WINDOW", "").strip()
        if not raw:
            return None
        try:
            window = float(raw)
        except ValueError:
            raise ValueError(f"OTP_REUSE_WINDOW: {raw!r} is not a number") from None
        return OtpGuard(window)

    @staticmethod
    def _digest(arg: str) -> str:
        return hashlib.sha256(arg.encode()).hexdigest()

    def reused(self, arg: str, now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        return self._last_hash == self._digest(arg) and now - self._last_at < self.window

    def note(self, arg: str, now: Optional[float] = None) -> None:
        self._last_hash = self._digest(arg)
        self._last_at = time.time() if now is None else now
