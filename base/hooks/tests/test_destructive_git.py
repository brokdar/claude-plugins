#!/usr/bin/env python3
"""Acceptance harness for base/hooks/block-destructive-git.py. Run it:

    python3 base/hooks/tests/test_destructive_git.py

Exits non-zero on any failure and prints a compact pass/fail summary. No
pytest, no third-party dependencies — this plugin repo has no test runner
of its own, and the point is that anyone reviewing a hook change can run
this directly.

WHAT IT PROVES

Every case in fixtures.json is fed to the real hook script as a JSON
PreToolUse payload on stdin (exactly how Claude Code invokes it), and its
BLOCK/ALLOW verdict is compared against the expected verdict. The fixture
file also records what the OLD substring-matching hook did (`baseline_main`),
so a case that is meant to FLIP (a false positive the port fixes, or a
wrapper bypass the port closes) is visibly distinguished from one that is
meant to HOLD (still correctly blocked/allowed).

Commands live in fixtures.json rather than inline in this file, and this
file is invoked without ever putting a destructive command on ITS OWN
command line, so that running this test suite does not itself trip any
live destructive-git guard (this repo's or another one's) watching the
Bash tool that runs it.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

HOOKS_DIR = Path(__file__).resolve().parent.parent
HOOK = HOOKS_DIR / "block-destructive-git.py"
FIXTURES = json.loads((Path(__file__).resolve().parent / "fixtures.json").read_text())

_FAILURES: list[str] = []
_PASSED = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global _PASSED
    if condition:
        _PASSED += 1
    else:
        _FAILURES.append(f"{name}{f' — {detail}' if detail else ''}")


def run_guard(command: str) -> str:
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    proc = subprocess.run(
        [sys.executable, str(HOOK)],
        input=payload,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return f"CRASH({proc.stderr.strip()[:200]})"
    if not proc.stdout.strip():
        return "ALLOW"
    try:
        decision = json.loads(proc.stdout).get("decision")
    except json.JSONDecodeError:
        return f"BADJSON({proc.stdout.strip()[:80]})"
    return "BLOCK" if decision == "block" else "ALLOW"


def test_guard() -> None:
    cases = FIXTURES["block-destructive-git.py"]
    flips = holds = 0
    for case in cases:
        verdict = run_guard(case["cmd"])
        check(
            case["id"],
            verdict == case["expect"],
            f"got {verdict}, want {case['expect']} — {case.get('note', '')}",
        )
        if case["expect"] != case.get("baseline_main"):
            flips += 1
        else:
            holds += 1
    print(f"  {len(cases)} cases ({flips} flip vs the old substring hook, {holds} hold)")


def test_import_from_arbitrary_cwd() -> None:
    """The hook is invoked as ${CLAUDE_PLUGIN_ROOT}/hooks/block-destructive-git.py —
    an absolute path from whatever cwd the session happens to be in — so its
    `from _cmdline import ...` must resolve without HOOKS_DIR on PYTHONPATH.
    Running the subprocess with cwd=/ (and a stripped-down PYTHONPATH) proves
    Python's own sys.path[0]-is-the-script's-directory behavior is what makes
    this self-contained, not an accident of how these tests happen to invoke it.
    """
    payload = json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": "git status"}}
    )
    proc = subprocess.run(
        [sys.executable, str(HOOK)],
        input=payload,
        capture_output=True,
        text=True,
        cwd="/",
        env={"PATH": "/usr/bin:/bin"},
    )
    check(
        "import: resolves _cmdline when run by absolute path from cwd=/",
        proc.returncode == 0 and "Traceback" not in proc.stderr,
        proc.stderr.strip()[:300],
    )


def main() -> int:
    print("block-destructive-git.py acceptance harness\n")
    for label, test in (
        ("guard cases", test_guard),
        ("self-contained import", test_import_from_arbitrary_cwd),
    ):
        before = len(_FAILURES)
        print(f"[{label}]")
        try:
            test()
        except Exception as error:  # a harness crash is a failure, not a traceback
            _FAILURES.append(f"{label} raised {error!r}")
        added = len(_FAILURES) - before
        print(
            f"  -> {'FAIL' if added else 'ok'}{f' ({added} failures)' if added else ''}\n"
        )

    print(f"{_PASSED} passed, {len(_FAILURES)} failed")
    for failure in _FAILURES:
        print(f"  FAIL {failure}")
    return 1 if _FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
