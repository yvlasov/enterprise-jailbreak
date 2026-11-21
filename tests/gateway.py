#!/usr/bin/env python3
"""Unit tests for the gateway contact budget (procwatch/gateway.py).

Pure state math with an injected clock — no container, no VPN:

    python tests/gateway.py

Exits 0 if every check passes, 1 otherwise.
"""

from __future__ import annotations

import os
import random
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "procwatch"))

from gateway import (  # noqa: E402
    CLASS_AUTH,
    CLASS_CLIENT,
    CLASS_IPC,
    CLASS_NOANSWER,
    BudgetConfig,
    GatewayBudget,
    classify_start_output,
)
from manager import is_noise  # noqa: E402
from helpers import check, section, summary  # noqa: E402


def make_budget(state_file: str, **over) -> GatewayBudget:
    cfg = BudgetConfig(
        min_dial_interval=15.0,
        cooldown_base=60.0,
        cooldown_max=900.0,
        cooldown_factor=2.0,
        jitter=0.0,
        otp_reuse_window=90.0,
        ipc_cooldown=0.0,  # gateway backoff tests; ipc pacing is its own test
        state_file=state_file,
        **over,
    )
    b = GatewayBudget(cfg=cfg, rng=random.Random(7))
    return b


def test_ipc_pacing(tmp: str):
    section("ipc cooldown: session-expiry pacing when a daemon gets bounced")
    # Default construction: a killed daemon leaks its gateway-side session
    # until the server expires it; the next dial waits a flat short window
    # instead of hammering a possibly full session pool ("auth OK, dies").
    b = GatewayBudget(cfg=BudgetConfig(state_file=tmp), rng=random.Random(3))
    t0 = 5_000_000.0
    d = b.note_failure(CLASS_IPC, t0)
    check("default ipc cooldown is 30s flat", d == 30.0)
    check(
        "no jitter or escalation on the flat window",
        b.note_failure(CLASS_IPC, t0 + 60) == 30.0 and b.fail_count == 0,
    )
    check("ipc still flags the daemon suspect", b.daemon_suspect)
    os.environ["GATEWAY_IPC_COOLDOWN"] = "0"
    check(
        "GATEWAY_IPC_COOLDOWN=0 disables the pacing",
        BudgetConfig.from_env().ipc_cooldown == 0.0,
    )
    os.environ.pop("GATEWAY_IPC_COOLDOWN", None)


def test_classify():
    section("failure classification")
    check(
        "ipc marker",
        classify_start_output("ERROR: [ipc] snxctl got no reply") == CLASS_IPC,
    )
    check(
        "auth marker",
        classify_start_output("ERROR: [auth] gateway rejected the credentials")
        == CLASS_AUTH,
    )
    check(
        "noanswer marker",
        classify_start_output("ERROR: [noanswer] timed out waiting") == CLASS_NOANSWER,
    )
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
    kept = "" if is_noise(noisy) else noisy + "\n"  # manager's filter + join
    check(
        "marker survives noise filtering into combined",
        classify_start_output(kept) == CLASS_AUTH,
    )
    check(
        "DEBUG-wrapped marker classifies directly",
        classify_start_output("DEBUG ... ERROR: [auth] gateway rejected ...")
        == CLASS_AUTH,
    )
    check("pure debug noise still filtered", is_noise("DEBUG handshake started"))


def test_usage_classification():
    """CLN-07: [usage] marker classified and recognised as a valid class."""
    section("CLN-07: [usage] classification")
    from gateway import CLASS_USAGE

    check(
        "[usage] marker classified",
        classify_start_output("ERROR: [usage] password not set") == CLASS_USAGE,
    )
    check(
        "[usage] with Forti-style text classified",
        classify_start_output("ERROR: [usage] FORTI_VPN_PASSWORD is not set")
        == CLASS_USAGE,
    )
    check(
        "[usage] survives noise filter",
        not is_noise("DEBUG ERROR: [usage] something"),
    )


def test_pacing(tmp: str):
    section("dial spacing (the 4/min cap)")
    b = make_budget(tmp)
    t0 = 1_000_000.0
    check("never dialed: not blocked", b.blocked_seconds(t0) == 0.0)
    b.note_dial_started(t0)
    check("10s after a dial: blocked 5s", abs(b.blocked_seconds(t0 + 10) - 5.0) < 1e-9)
    check("15s after a dial: free", b.blocked_seconds(t0 + 15) == 0.0)


def test_backoff(tmp: str):
    section("failure-driven backoff, class-aware")
    b = make_budget(tmp)
    t0 = 2_000_000.0
    b.note_dial_started(t0)

    d = b.note_failure(CLASS_IPC, t0 + 1)
    check("ipc imposes no gateway cooldown when ipc_cooldown=0", d == 0.0)
    check("ipc marks the daemon suspect", b.daemon_suspect is True)
    check("ipc does not count against the gateway budget", b.fail_count == 0)
    check(
        "ipc still respects the plain spacing",
        abs(b.blocked_seconds(t0 + 14) - 1.0) < 1e-9,
    )

    d = b.note_failure(CLASS_NOANSWER, t0 + 16)
    check("noanswer: first cooldown is base (60)", abs(d - 60.0) < 0.01)
    b.note_dial_started(t0 + 80)
    d = b.note_failure(CLASS_NOANSWER, t0 + 80)
    check("noanswer: second cooldown doubles (120)", abs(d - 120.0) < 0.01)
    for _ in range(6):
        b.note_dial_started(t0 + 200)
        d = b.note_failure(CLASS_NOANSWER, t0 + 200)
    check(f"cooldown caps at 900 (got {d:.0f})", d <= 900.0 * 1.001)

    b.note_success(t0 + 1000)
    check(
        "success clears the failure ladder",
        b.fail_count == 0 and b.cooldown_until == 0.0 and not b.daemon_suspect,
    )

    b.note_dial_started(t0 + 1000)
    d = b.note_failure(CLASS_AUTH, t0 + 1001)
    check("auth: flat double-base cooldown (120)", abs(d - 120.0) < 0.01)
    b.note_dial_started(t0 + 2000)
    d = b.note_failure(CLASS_AUTH, t0 + 2001)
    check("auth does not escalate (still 120)", abs(d - 120.0) < 0.01)


def test_persistence(tmp: str):
    section("state survives a process restart (the compose-restart recovery)")
    b = make_budget(tmp)
    t0 = 3_000_000.0
    b.note_dial_started(t0)
    b.note_failure(CLASS_NOANSWER, t0)

    b2 = make_budget(tmp)
    b2._load()
    check("cooldown deadline reloads", abs(b2.cooldown_until - b.cooldown_until) < 1e-9)
    check("fail ladder reloads", b2.fail_count == b.fail_count)
    check(
        "blocked countdown continues from the file", b2.blocked_seconds(t0 + 10) >= 50.0
    )

    Path(tmp).write_text("{not json")
    b3 = make_budget(tmp)
    b3._load()
    check("corrupt state file falls back to a clean slate", b3.fail_count == 0)

    with open(tmp) as f:
        mode = oct(os.stat(tmp).st_mode & 0o777)
    check("state file is 0600", mode == "0o600")


def test_otp_guard(tmp: str):
    section("OTP reuse window")
    b = make_budget(tmp)
    t0 = 4_000_000.0
    b.note_arg("123456", t0)
    check("same code inside the window is rejected", b.arg_reused("123456", t0 + 60))
    check("different code is accepted", not b.arg_reused("654321", t0 + 60))
    check("same code after the window is accepted", not b.arg_reused("123456", t0 + 91))
    b.note_arg("sup3rc0de", t0)
    check("only the hash is stored", "sup3rc0de" not in Path(tmp).read_text())


def test_env_toggle():
    section("enablement")
    os.environ.pop("GATEWAY_STATE_FILE", None)
    check("disabled when GATEWAY_STATE_FILE is unset", not GatewayBudget.enabled())
    os.environ["GATEWAY_STATE_FILE"] = "/run/x.json"
    check("enabled when set", GatewayBudget.enabled())
    c = BudgetConfig.from_env()
    os.environ["GATEWAY_MIN_DIAL_INTERVAL"] = "20"
    c2 = BudgetConfig.from_env()
    check(
        "env override parsed",
        c.min_dial_interval == 15.0 and c2.min_dial_interval == 20.0,
    )
    os.environ["GATEWAY_MIN_DIAL_INTERVAL"] = "not-a-number"
    check(
        "garbage falls back to the default",
        BudgetConfig.from_env().min_dial_interval == 15.0,
    )
    os.environ.pop("GATEWAY_STATE_FILE", None)
    os.environ.pop("GATEWAY_MIN_DIAL_INTERVAL", None)


def test_range_validation(tmp: str):
    """FEA-06: BudgetConfig.from_env validates numeric ranges.
    Non-numeric garbage keeps the default; out-of-range values raise ValueError."""
    section("FEA-06: BudgetConfig range validation")
    os.environ.pop("GATEWAY_STATE_FILE", None)

    # --- boundary values accepted ---
    os.environ["GATEWAY_MIN_DIAL_INTERVAL"] = "0"
    os.environ["GATEWAY_COOLDOWN_BASE"] = "0.01"
    os.environ["GATEWAY_COOLDOWN_MAX"] = "100"
    os.environ["GATEWAY_COOLDOWN_FACTOR"] = "1"
    os.environ["GATEWAY_JITTER"] = "0"
    os.environ["GATEWAY_OTP_REUSE_WINDOW"] = "0.01"
    os.environ["GATEWAY_IPC_COOLDOWN"] = "0"
    try:
        c = BudgetConfig.from_env()
        check("boundary: min_dial_interval=0 accepted", c.min_dial_interval == 0)
        check("boundary: cooldown_base>0 accepted", c.cooldown_base > 0)
        check(
            "boundary: cooldown_max>=cooldown_base", c.cooldown_max >= c.cooldown_base
        )
        check("boundary: cooldown_factor=1 accepted", c.cooldown_factor == 1)
        check("boundary: jitter=0 accepted", c.jitter == 0)
        check("boundary: otp_reuse_window>0 accepted", c.otp_reuse_window > 0)
        check("boundary: ipc_cooldown=0 accepted", c.ipc_cooldown == 0)
    finally:
        for k in (
            "GATEWAY_MIN_DIAL_INTERVAL",
            "GATEWAY_COOLDOWN_BASE",
            "GATEWAY_COOLDOWN_MAX",
            "GATEWAY_COOLDOWN_FACTOR",
            "GATEWAY_JITTER",
            "GATEWAY_OTP_REUSE_WINDOW",
            "GATEWAY_IPC_COOLDOWN",
        ):
            os.environ.pop(k, None)

    # --- out-of-range values raise ValueError ---
    tests = [
        ("GATEWAY_MIN_DIAL_INTERVAL", "-1", "below minimum 0"),
        ("GATEWAY_COOLDOWN_BASE", "0", "must be > 0"),
        ("GATEWAY_COOLDOWN_MAX", "10", "must be >= GATEWAY_COOLDOWN_BASE"),
        ("GATEWAY_COOLDOWN_FACTOR", "0.5", "below minimum 1"),
        ("GATEWAY_JITTER", "-0.1", "below minimum 0"),
        ("GATEWAY_JITTER", "1.5", "exceeds maximum 1"),
        ("GATEWAY_OTP_REUSE_WINDOW", "0", "must be > 0"),
        ("GATEWAY_IPC_COOLDOWN", "-1", "below minimum 0"),
    ]
    for var, val, msg_hint in tests:
        os.environ[var] = val
        try:
            BudgetConfig.from_env()
            check(f"{var}={val}: ValueError raised", False)
        except ValueError as e:
            check(f"{var}={val}: ValueError ({msg_hint})", msg_hint in str(e))
        except Exception as e:
            check(f"{var}={val}: ValueError, not {type(e).__name__}", False)
        finally:
            os.environ.pop(var, None)

    # --- garbage still defaults (no ValueError) ---
    os.environ["GATEWAY_MIN_DIAL_INTERVAL"] = "not-a-number"
    c = BudgetConfig.from_env()
    check("garbage keeps default (no crash)", c.min_dial_interval == 15.0)
    os.environ.pop("GATEWAY_MIN_DIAL_INTERVAL", None)


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="gwtest.")
    paths = {
        name: os.path.join(tmpdir, name + ".json")
        for name in ("pacing", "backoff", "ipc", "persist", "otp")
    }
    try:
        test_classify()
        test_usage_classification()
        test_pacing(paths["pacing"])
        test_backoff(paths["backoff"])
        test_ipc_pacing(paths["ipc"])
        test_persistence(paths["persist"])
        test_otp_guard(paths["otp"])
        test_env_toggle()
        test_range_validation(paths["persist"])
    finally:
        for p in paths.values():
            try:
                os.unlink(p)
            except OSError:
                pass
        os.rmdir(tmpdir)

    _, failed = summary()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
