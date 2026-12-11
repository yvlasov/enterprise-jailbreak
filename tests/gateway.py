#!/usr/bin/env python3
"""Unit tests for dial failure classes and the OTP reuse guard
(procwatch/gateway.py). Pure logic with an injected clock — no container:

    python tests/gateway.py

Exits 0 if every check passes, 1 otherwise.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "procwatch"))

from gateway import (  # noqa: E402
    CLASS_AUTH,
    CLASS_CLIENT,
    CLASS_IPC,
    CLASS_NOANSWER,
    CLASS_USAGE,
    OtpGuard,
    classify_start_output,
)
from manager import RC_OTP_REUSED, is_noise, rc_to_http  # noqa: E402
from helpers import check, section, summary  # noqa: E402


def test_classify():
    section("failure classification")
    check("ipc marker", classify_start_output("ERROR: [ipc] snxctl got no reply") == CLASS_IPC)
    check(
        "auth marker",
        classify_start_output("ERROR: [auth] gateway rejected the credentials") == CLASS_AUTH,
    )
    check(
        "noanswer marker (3s confirm window)",
        classify_start_output("ERROR: [noanswer] no connection confirmation within 3s")
        == CLASS_NOANSWER,
    )
    check("usage marker", classify_start_output("ERROR: [usage] no OTP supplied") == CLASS_USAGE)
    check(
        "unknown marker falls back to client",
        classify_start_output("ERROR: [bogus] something") == CLASS_CLIENT,
    )
    check(
        "bare ERROR without a class is client",
        classify_start_output("ERROR: something exploded") == CLASS_CLIENT,
    )
    check("empty output is client", classify_start_output("") == CLASS_CLIENT)
    # BUG-12: a line carrying the failure marker must survive the noise
    # filter, or the class never reaches classify_start_output via combined.
    noisy = "DEBUG trace ERROR: [auth] gateway rejected"
    check("failure marker is not noise", not is_noise(noisy))
    check("pure debug noise still filtered", is_noise("DEBUG handshake started"))


def test_otp_guard():
    section("OTP reuse guard")
    g = OtpGuard(90.0)
    t0 = 4_000_000.0
    check("fresh guard accepts any code", not g.reused("123456", t0))
    g.note("123456", t0)
    check("same code inside the window is rejected", g.reused("123456", t0 + 60))
    check("different code is accepted", not g.reused("654321", t0 + 60))
    check("same code after the window is accepted", not g.reused("123456", t0 + 91))
    g.note("sup3rc0de", t0)
    check("only the hash is kept", "sup3rc0de" not in repr(vars(g)))


def test_otp_env():
    section("OTP guard enablement")
    os.environ.pop("OTP_REUSE_WINDOW", None)
    check("off when OTP_REUSE_WINDOW is unset", OtpGuard.from_env() is None)
    os.environ["OTP_REUSE_WINDOW"] = "45"
    g = OtpGuard.from_env()
    check("window parsed from env", g is not None and g.window == 45.0)
    for bad in ("0", "-5", "soon"):
        os.environ["OTP_REUSE_WINDOW"] = bad
        try:
            OtpGuard.from_env()
            check(f"OTP_REUSE_WINDOW={bad} rejected", False)
        except ValueError:
            check(f"OTP_REUSE_WINDOW={bad} rejected", True)
    os.environ.pop("OTP_REUSE_WINDOW", None)


def test_rc_to_http():
    section("refusal channel")
    code, body = rc_to_http(RC_OTP_REUSED, "already submitted")
    check("OTP reuse → 409", code == 409)
    check("409 detail carries reason + message", body["detail"]["reason"] == "otp_reused")
    check(
        "rc 0 → 200 ok", rc_to_http(0, "x") == (200, {"ok": True, "returncode": 0, "output": "x"})
    )
    check("rc 75 is no longer special (no cooldown channel)", rc_to_http(75, "x")[0] == 200)


def main() -> int:
    test_classify()
    test_otp_guard()
    test_otp_env()
    test_rc_to_http()
    _, failed = summary()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
