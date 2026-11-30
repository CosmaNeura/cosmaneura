"""Guard production-checks script import path after common-setup/direnv.

common-setup loads .envrc → .env / .env.shared, which export PYTHONSAFEPATH=1
and PYTHONPATH=. With safe-path enabled, running
`python3 ops/production-checks/admission.py` from the repo root does not put
the script directory on sys.path, so sibling imports (contract, admission, …)
fail with ModuleNotFoundError. Workflow steps must set PYTHONPATH to the
package directory (absolute via github.workspace so working-directory: infra
still works for render_plan.py).

Parsing stays regex-only (no PyYAML) so Backend quality can collect this
module with the same stdlib-only footprint as the other production-checks
gate tests.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE.parent.parent
WORKFLOWS = REPO_ROOT / ".github/workflows"
EXPECTED_PYTHONPATH = "${{ github.workspace }}/ops/production-checks"
SCRIPT_NAMES = (
    "admission.py",
    "carrier.py",
    "probe_image.py",
    "render_plan.py",
)
SCRIPT_RE = re.compile(
    r"python3\s+(?:\.\./)?ops/production-checks/("
    + "|".join(re.escape(name) for name in SCRIPT_NAMES)
    + r")\b"
)
STEP_SPLIT_RE = re.compile(r"(?m)^      - ")
JOB_SPLIT_RE = re.compile(r"(?m)^  ([\w-]+):\n")
ANCHOR_ENV_RE = re.compile(r"(?m)^        env: \*([A-Za-z_][\w-]*)\s*$")
INLINE_PYTHONPATH_RE = re.compile(
    r"(?m)^          PYTHONPATH:\s*(\$\{\{\s*github\.workspace\s*\}\}/ops/production-checks)\s*$"
)
NAMED_ANCHOR_RE = re.compile(
    r"(?m)^        env: &([A-Za-z_][\w-]*)\n((?:          .*\n)+)"
)


def _anchor_pythonpaths(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for match in NAMED_ANCHOR_RE.finditer(text):
        name, body = match.group(1), match.group(2)
        path_match = INLINE_PYTHONPATH_RE.search(body)
        if path_match:
            found[name] = path_match.group(1)
    return found


def _step_pythonpath(step: str, anchors: dict[str, str]) -> str | None:
    inline = INLINE_PYTHONPATH_RE.search(step)
    if inline:
        return inline.group(1)
    alias = ANCHOR_ENV_RE.search(step)
    if alias:
        return anchors.get(alias.group(1))
    return None


def _step_name(step: str, index: int) -> str:
    match = re.search(r"(?m)^(?:- )?name:\s*(.+)\s*$", step)
    if match:
        return match.group(1).strip()
    return f"step-{index}"


def affected_steps():
    """Yield (workflow_name, job_name, step_name, script, pythonpath) for each hit."""
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        text = workflow.read_text()
        anchors = _anchor_pythonpaths(text)
        _, *jobs = JOB_SPLIT_RE.split(text)
        for job_name, body in zip(jobs[::2], jobs[1::2], strict=True):
            steps = STEP_SPLIT_RE.split(body)
            for index, step in enumerate(steps[1:], start=0):
                match = SCRIPT_RE.search(step)
                if not match:
                    continue
                yield (
                    workflow.name,
                    job_name,
                    _step_name(step, index),
                    match.group(1),
                    _step_pythonpath(step, anchors),
                )


class WorkflowPythonpathTests(unittest.TestCase):
    def test_every_production_checks_script_step_sets_package_pythonpath(self):
        found = list(affected_steps())
        self.assertGreaterEqual(
            len(found),
            21,
            "expected the known production-checks script callers; sweep stalled?",
        )
        for workflow, job, name, script, pythonpath in found:
            with self.subTest(workflow=workflow, job=job, step=name, script=script):
                self.assertEqual(
                    pythonpath,
                    EXPECTED_PYTHONPATH,
                    f"{workflow} / {job} / {name} must set "
                    f"PYTHONPATH={EXPECTED_PYTHONPATH!r} so sibling imports "
                    f"work after common-setup (PYTHONSAFEPATH=1 PYTHONPATH=.)",
                )


class ScriptImportUnderSafepathTests(unittest.TestCase):
    def test_repo_root_pythonpath_alone_cannot_import_siblings(self):
        """Documents the failure mode fixed by the workflow PYTHONPATH override."""
        proc = subprocess.run(
            [sys.executable, str(PACKAGE / "admission.py"), "--help"],
            cwd=REPO_ROOT,
            env={
                **os.environ,
                "PYTHONSAFEPATH": "1",
                "PYTHONPATH": ".",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("No module named 'contract'", proc.stderr)

    def test_workflow_pythonpath_lets_each_script_pass_import(self):
        """Run each affected entrypoint the way fixed workflow steps do."""
        package_path = str(PACKAGE)
        commands = {
            "admission.py": [sys.executable, str(PACKAGE / "admission.py"), "--help"],
            "carrier.py": [sys.executable, str(PACKAGE / "carrier.py"), "--help"],
            "probe_image.py": [
                sys.executable,
                str(PACKAGE / "probe_image.py"),
                "--help",
            ],
            "render_plan.py": [sys.executable, str(PACKAGE / "render_plan.py")],
        }
        # render_plan reads stdin JSON; empty input exits 1 with a safe message
        # after successful imports — that is enough to prove the path works.
        seen = {step[3] for step in affected_steps()}
        self.assertTrue(seen)
        for script_name in sorted(seen):
            with self.subTest(script=script_name):
                run_kwargs = {
                    "args": commands[script_name],
                    "cwd": REPO_ROOT,
                    "env": {
                        **os.environ,
                        "PYTHONSAFEPATH": "1",
                        "PYTHONPATH": package_path,
                    },
                    "capture_output": True,
                    "text": True,
                    "check": False,
                }
                if script_name == "render_plan.py":
                    run_kwargs["input"] = "{}"
                proc = subprocess.run(**run_kwargs)
                combined = f"{proc.stdout}{proc.stderr}"
                self.assertNotIn(
                    "No module named",
                    combined,
                    f"{script_name} still fails sibling import under workflow PYTHONPATH",
                )
                if script_name == "render_plan.py":
                    self.assertIn(
                        "OpenTofu plan could not be rendered safely.",
                        proc.stderr,
                    )
                else:
                    self.assertEqual(
                        proc.returncode,
                        0,
                        msg=f"{script_name} exited {proc.returncode}: {proc.stderr}",
                    )


if __name__ == "__main__":
    unittest.main()
