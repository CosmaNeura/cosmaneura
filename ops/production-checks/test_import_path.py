"""Guard production-checks and Release-path script import paths.

common-setup loads .envrc → .env / .env.shared, which export PYTHONSAFEPATH=1
and PYTHONPATH=. With safe-path on, running a script by path from the repo
root does not put that script's directory on sys.path, so sibling imports
fail.

Fix split (Fable to confirm):
- ops/production-checks callers in Plan/Apply/Release/Build: step-level
  PYTHONPATH=${{ github.workspace }}/ops/production-checks (carrier.py :1-32
  must stay pinned, so no sys.path edit there).
- scripts/ Release helpers: the same sys.path insert block already used by
  release_verified_candidate_ops.py, so deploy.sh callers are covered too.
- run_production_checks.yml has no common-setup, so it keeps default path
  behavior and must not carry the step PYTHONPATH override.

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
SCRIPTS = REPO_ROOT / "scripts"
WORKFLOWS = REPO_ROOT / ".github/workflows"
EXPECTED_PYTHONPATH = "${{ github.workspace }}/ops/production-checks"
# Workflows that load common-setup (and therefore PYTHONSAFEPATH) before some
# production-checks script steps. run_production_checks.yml is intentionally
# excluded: it never runs common-setup.
PYTHONPATH_WORKFLOWS = frozenset(
    {
        "infra_production_plan_local.yml",
        "infra_apply_local.yml",
        "release_verified_candidate.yml",
        "build_and_publish_local.yml",
    }
)
PRODUCTION_CHECK_SCRIPTS = (
    "admission.py",
    "carrier.py",
    "probe_image.py",
    "render_plan.py",
    "stage_b_preflight.py",
)
PRODUCTION_CHECK_RE = re.compile(
    r"python3\s+(?:\.\./)?ops/production-checks/("
    + "|".join(re.escape(name) for name in PRODUCTION_CHECK_SCRIPTS)
    + r")\b"
)
# Release-path scripts that import siblings and must self-seed sys.path.
RELEASE_SCRIPTS = (
    "production_core_candidate.py",
    "production_core_runtime_binding.py",
    "session_prep_production_frontend_admission.py",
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
SCRIPTS_PATH_BLOCK_RE = re.compile(
    r"_SCRIPTS = Path\(__file__\)\.resolve\(\)\.parent\n"
    r"if str\(_SCRIPTS\) not in sys\.path:\n"
    r"    sys\.path\.insert\(0, str\(_SCRIPTS\)\)\n"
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


def production_check_steps():
    """Yield (workflow, job, step, script, pythonpath) for production-checks callers."""
    for workflow in sorted(WORKFLOWS.glob("*.yml")):
        if workflow.name not in PYTHONPATH_WORKFLOWS:
            continue
        text = workflow.read_text()
        anchors = _anchor_pythonpaths(text)
        _, *jobs = JOB_SPLIT_RE.split(text)
        for job_name, body in zip(jobs[::2], jobs[1::2], strict=True):
            steps = STEP_SPLIT_RE.split(body)
            for index, step in enumerate(steps[1:], start=0):
                match = PRODUCTION_CHECK_RE.search(step)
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
    def test_every_common_setup_production_checks_step_sets_package_pythonpath(self):
        found = list(production_check_steps())
        self.assertGreaterEqual(
            len(found),
            16,
            "expected Plan/Apply/Release/Build production-checks callers",
        )
        for workflow, job, name, script, pythonpath in found:
            with self.subTest(workflow=workflow, job=job, step=name, script=script):
                self.assertEqual(
                    pythonpath,
                    EXPECTED_PYTHONPATH,
                    f"{workflow} / {job} / {name} must set "
                    f"PYTHONPATH={EXPECTED_PYTHONPATH!r} after common-setup",
                )

    def test_run_production_checks_does_not_set_step_pythonpath(self):
        text = (WORKFLOWS / "run_production_checks.yml").read_text()
        self.assertNotIn("common-setup", text)
        self.assertNotIn(
            "PYTHONPATH: ${{ github.workspace }}/ops/production-checks",
            text,
        )


class ScriptImportUnderSafepathTests(unittest.TestCase):
    def test_repo_root_pythonpath_alone_cannot_import_ops_siblings_without_override(
        self,
    ):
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

    def test_workflow_pythonpath_lets_each_ops_script_pass_import(self):
        """Run each ops entrypoint the way fixed workflow steps do."""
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
            "stage_b_preflight.py": [
                sys.executable,
                str(PACKAGE / "stage_b_preflight.py"),
                "--help",
            ],
        }
        seen = {step[3] for step in production_check_steps()}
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


class ReleaseScriptsImportPathTests(unittest.TestCase):
    def test_release_scripts_seed_their_own_directory_on_sys_path(self):
        for name in RELEASE_SCRIPTS:
            with self.subTest(script=name):
                text = (SCRIPTS / name).read_text()
                self.assertRegex(
                    text,
                    SCRIPTS_PATH_BLOCK_RE,
                    f"{name} must insert its own directory on sys.path "
                    f"(same block as release_verified_candidate_ops.py)",
                )

    def test_release_scripts_import_siblings_under_safepath(self):
        """Under PYTHONSAFEPATH=1 PYTHONPATH=., each Release script imports siblings."""
        for name in RELEASE_SCRIPTS:
            with self.subTest(script=name):
                proc = subprocess.run(
                    [sys.executable, str(SCRIPTS / name), "--help"],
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
                combined = f"{proc.stdout}{proc.stderr}"
                self.assertNotIn(
                    "No module named",
                    combined,
                    f"{name} still fails sibling import under safepath",
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    msg=f"{name} exited {proc.returncode}: {proc.stderr}",
                )


if __name__ == "__main__":
    unittest.main()
