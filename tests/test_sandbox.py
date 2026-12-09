"""The pattern validator's isolation and its report to the agent.

The code it runs is model output that a user can steer, so the tests that
matter most here are the escapes: a secret in the server's environment must
not be readable, and a pattern that eats memory or floods its output must be
stopped. The Node-backed tests are skipped when the sandbox isn't installed.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))

from backend import sandbox  # noqa: E402

needs_node = pytest.mark.skipif(
    sandbox.sandbox_problem() is not None,
    reason=f"sandbox unavailable: {sandbox.sandbox_problem()}",
)


def test_permission_flags_are_present():
    assert "--permission" in sandbox.SANDBOX_FLAGS
    assert f"--allow-fs-read={sandbox.SANDBOX_DIR}" in sandbox.SANDBOX_FLAGS
    assert any(flag.startswith("--max-old-space-size=") for flag in sandbox.SANDBOX_FLAGS)


def test_child_env_carries_nothing_but_path(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-never-reach-node")
    assert set(sandbox.sandbox_env()) == {"PATH"}


@needs_node
def test_server_secrets_are_not_visible_to_the_pattern(monkeypatch):
    monkeypatch.setenv("STRUDEL_AUDIT_CANARY", "canary-6f1d2e")
    # JSON.parse puts its input in the error message, which is exactly how a
    # secret would ride back to the agent if the env were inherited.
    out = sandbox.run_pattern("s('bd').fast(JSON.parse(process.env.STRUDEL_AUDIT_CANARY))")
    assert "canary-6f1d2e" not in out
    assert out.startswith("INVALID")


@needs_node
def test_a_working_pattern_is_valid():
    out = sandbox.run_pattern('s("bd sd [~ bd] sd, hh*8")')
    assert out.startswith("VALID")
    assert "bd" in out


@needs_node
def test_an_unknown_function_is_invalid():
    out = sandbox.run_pattern("s('bd').notAThing(2)")
    assert out.startswith("INVALID")
    assert "notAThing" in out


@needs_node
def test_a_heap_hog_is_stopped():
    out = sandbox.run_pattern("let a=[]; for(;;){a.push({x:new Array(1000).fill('x')})}\ns('bd')")
    assert "too much memory" in out


@needs_node
def test_a_log_flood_is_dropped_not_buffered():
    started = time.monotonic()
    out = sandbox.run_pattern("for(let i=0;i<2e6;i++){console.log('spam '+i)}\ns('bd')")
    assert out.startswith("VALID")
    assert time.monotonic() - started < 10


def test_describe_reports_a_crash_by_its_last_stderr_line():
    out = sandbox.describe("not json", "banner\nSomething broke\n")
    assert out == "The validator crashed: Something broke"


def test_describe_reports_a_heap_crash_as_memory():
    stderr = "FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory"
    assert "too much memory" in sandbox.describe("", stderr)


def test_describe_passes_warnings_back_as_instructions():
    report = (
        '{"ok": true, "cycles_queried": 4, "events": 0, "cpm": 30, "sounds": [],'
        ' "distinct_notes": 0, "warnings": ["It is silent."]}'
    )
    out = sandbox.describe(report, "")
    assert out.startswith("VALID. Over 4 cycles it produces 0 events.")
    assert "Tempo: 30 cycles per minute." in out
    assert "WARNING: It is silent. Fix this and validate again." in out
