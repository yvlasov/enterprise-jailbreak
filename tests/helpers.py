"""Shared test helpers for smoke.py and gateway.py.

Kept small — only the check/section pair that both suites use.
"""

_results: list[bool] = []


def check(label: str, cond) -> bool:
    ok = bool(cond)
    _results.append(ok)
    print(f"  {'PASS' if ok else 'FAIL'}  {label}")
    return ok


def section(title: str):
    print(f"\n== {title} ==")


def summary() -> tuple[int, int]:
    failed = _results.count(False)
    total = len(_results)
    print(
        f"\n{total - failed}/{total} checks passed"
        f"{'' if not failed else f' — {failed} FAILED'}"
    )
    return total, failed
