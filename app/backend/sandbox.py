"""Run a candidate Strudel pattern in the Node sandbox and describe the result.

This is the body of the agent's `validate_pattern` tool. It lives apart from
backend.core, and like models.py it has no heavy imports, so it can be tested
without building BM25 or opening Pinecone.

The code being run is model output, and whoever is typing can steer the model,
so treat it as hostile. Three things contain it, and none of them is optional:

- Node's permission model (SANDBOX_FLAGS): no filesystem writes, no network,
  no subprocesses, and reads only inside sandbox/.
- A scrubbed environment (sandbox_env). --permission does not gate
  process.env, and load_dotenv() has already put the API keys into this
  process's environment. Inherited, they were one
  `JSON.parse(process.env.OPENAI_API_KEY)` away from appearing in an error
  message the agent repeats to the user.
- A heap ceiling (--max-old-space-size). It bounds ordinary JS objects. Typed
  arrays are allocated outside that heap, so a hard memory cap has to come
  from the deployment (a container memory limit), not from here.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Dict, Optional

# app/backend/ -> app/ -> project root -> sandbox/
SANDBOX_DIR = Path(__file__).resolve().parent.parent.parent / "sandbox"
SANDBOX_ENTRY = SANDBOX_DIR / "validate.mjs"

# A query over four cycles is arithmetic; a second is already generous. The
# ceiling exists for the pattern that loops forever, not for the slow one.
SANDBOX_TIMEOUT_SEC = 20

# Importing Strudel and querying a pattern needs a few tens of MB.
SANDBOX_HEAP_MB = 256

# Node's permission model, verified against this sandbox: without the first two
# flags evaluated code writes to the filesystem and opens sockets freely, and
# with them filesystem writes, network and subprocesses are all denied. Read
# access is granted only to the sandbox directory, which is where its own
# modules live.
SANDBOX_FLAGS = [
    "--permission",
    f"--allow-fs-read={SANDBOX_DIR}",
    f"--max-old-space-size={SANDBOX_HEAP_MB}",
]

# Each validation is a Node process. An agent loop may validate several times
# and requests run in parallel worker threads, so without a ceiling a burst of
# traffic forks an unbounded number of them. Callers past the limit wait.
MAX_CONCURRENT = 4
_slots = threading.BoundedSemaphore(MAX_CONCURRENT)


def sandbox_problem() -> Optional[str]:
    """Why the validator can't run, or None when it can."""
    if not shutil.which("node"):
        return "Node.js is not installed"
    if not SANDBOX_ENTRY.exists() or not (SANDBOX_DIR / "node_modules").exists():
        return "the sandbox is not installed (run `npm install` in sandbox/)"
    return None


def sandbox_env() -> Dict[str, str]:
    """The child's entire environment: PATH, so `node` resolves, and nothing else."""
    return {"PATH": os.environ.get("PATH", "")}


def run_pattern(code: str) -> str:
    """Evaluate `code` in the sandbox and return the text the agent reads."""
    problem = sandbox_problem()
    if problem:
        return (
            f"The validator is unavailable: {problem}. "
            "Answer from the documentation alone and say the pattern is unverified."
        )

    with _slots:
        try:
            finished = subprocess.run(
                ["node", *SANDBOX_FLAGS, str(SANDBOX_ENTRY)],
                input=code,
                capture_output=True,
                text=True,
                timeout=SANDBOX_TIMEOUT_SEC,
                cwd=SANDBOX_DIR,
                env=sandbox_env(),
            )
        except subprocess.TimeoutExpired:
            return (
                f"The pattern did not finish within {SANDBOX_TIMEOUT_SEC} seconds. "
                "Something in it loops forever. Simplify it and try again."
            )

    return describe(finished.stdout, finished.stderr)


def describe(stdout: str, stderr: str) -> str:
    """The sandbox's raw output -> a report the agent can act on."""
    try:
        report = json.loads(stdout)
    except json.JSONDecodeError:
        # The sandbox writes JSON on stdout and everything else on stderr, so
        # this means it died before it could report - a crash, not a bad pattern.
        if "heap out of memory" in (stderr or "").lower():
            return (
                "The pattern used too much memory and was stopped. "
                "Simplify it and validate again."
            )
        detail = (stderr or "").strip().splitlines()
        return "The validator crashed: " + (detail[-1] if detail else "no output.")

    if not report.get("ok"):
        return (
            f"INVALID ({report.get('stage', 'unknown')} stage): {report.get('error')}\n"
            "Fix the pattern and validate it again."
        )

    lines = [
        f"VALID. Over {report['cycles_queried']} cycles it produces "
        f"{report['events']} events."
    ]
    if report.get("sounds"):
        lines.append(f"Sounds used: {', '.join(report['sounds'])}.")
    if report.get("distinct_notes"):
        lines.append(f"Distinct notes: {report['distinct_notes']}.")
    if report.get("cpm") is not None:
        lines.append(f"Tempo: {report['cpm']} cycles per minute.")
    for warning in report.get("warnings", []):
        lines.append(f"WARNING: {warning} Fix this and validate again.")
    return " ".join(lines)
