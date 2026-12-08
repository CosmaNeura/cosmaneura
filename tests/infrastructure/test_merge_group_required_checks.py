from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
PR_CHECKS = ROOT / ".github/workflows/pull_request_checks.yml"
CHANGE_BUDGET = ROOT / ".github/workflows/change-budget.yml"
REQUIRED_CHECK_WORKFLOWS = {
    "Backend": PR_CHECKS,
    "Frontend": PR_CHECKS,
    "change-budget": CHANGE_BUDGET,
}
REQUIRED_JOB_NAMES = ("Backend", "Frontend", "change-budget")


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _on_block(workflow: dict) -> dict:
    return workflow["on"] if "on" in workflow else workflow[True]


def test_required_check_workflows_subscribe_to_merge_group() -> None:
    for path in {PR_CHECKS, CHANGE_BUDGET}:
        triggers = _on_block(_load(path))
        assert "merge_group" in triggers, path.name
        assert triggers["merge_group"] == {"types": ["checks_requested"]}, path.name


def test_merge_group_selects_full_suite_not_draft_light_mode() -> None:
    source = PR_CHECKS.read_text(encoding="utf-8")
    workflow = _load(PR_CHECKS)
    jobs = workflow["jobs"]

    assert "github.event_name == 'pull_request'" in source
    assert (
        "github.event.pull_request.draft == true"
        in jobs["ci-mode"]["steps"][0]["env"]["LIGHT"]
    )
    light = jobs["ci-mode"]["steps"][0]["env"]["LIGHT"]
    assert "merge_group" not in light or "event_name == 'pull_request'" in light
    assert light.startswith("${{ github.event_name == 'pull_request' &&")

    assert jobs["backend-tests"]["if"] == "needs.ci-mode.outputs.full != 'false'"
    assert (
        jobs["scribe-runtime-real-build"]["if"]
        == "needs.ci-mode.outputs.full != 'false'"
    )
    assert "if" not in jobs["web"]
    assert "if" not in jobs["backend-quality"]
    assert jobs["app"]["if"] == "${{ always() }}"


def test_merge_group_does_not_skip_required_jobs_via_paths_or_ifs() -> None:
    for path in {PR_CHECKS, CHANGE_BUDGET}:
        source = path.read_text(encoding="utf-8")
        workflow = _load(path)
        preamble = source[: source.index("jobs:\n")]
        assert "paths:" not in preamble, path.name
        assert "paths-ignore:" not in preamble, path.name
        merge_group = _on_block(workflow)["merge_group"]
        assert "paths" not in merge_group, path.name
        assert "paths-ignore" not in merge_group, path.name

    pr_jobs = _load(PR_CHECKS)["jobs"]
    for job_id, expected_name in (
        ("app", "Backend"),
        ("web", "Frontend"),
    ):
        job = pr_jobs[job_id]
        assert job["name"] == expected_name
        job_if = str(job.get("if", ""))
        assert "draft" not in job_if
        assert "merge_group" not in job_if or "always()" in job_if

    budget = _load(CHANGE_BUDGET)["jobs"]["change-budget"]
    assert budget["name"] == "change-budget"
    assert "if" not in budget


def test_required_check_job_names_match_master_ruleset_contexts() -> None:
    reported = {
        job["name"]
        for path in {PR_CHECKS, CHANGE_BUDGET}
        for job in _load(path)["jobs"].values()
        if "name" in job
    }
    for context in REQUIRED_JOB_NAMES:
        assert context in reported
    assert set(REQUIRED_CHECK_WORKFLOWS) == set(REQUIRED_JOB_NAMES)


def test_pull_request_head_refs_keep_working_on_merge_group() -> None:
    source = PR_CHECKS.read_text(encoding="utf-8")
    assert (
        "ref: ${{ github.event.pull_request.head.sha || github.event.merge_group.head_sha }}"
        in source
    )
    assert source.count("github.event.pull_request.head.sha") == 1
    assert source.count("github.event.merge_group.head_sha") == 1


def test_change_budget_resolves_merge_group_diff_from_base_and_head_sha() -> None:
    source = CHANGE_BUDGET.read_text(encoding="utf-8")
    workflow = _load(CHANGE_BUDGET)
    job = workflow["jobs"]["change-budget"]

    assert job["env"]["BASE_SHA"] == "${{ github.event.merge_group.base_sha }}"
    assert job["env"]["HEAD_SHA"] == "${{ github.event.merge_group.head_sha }}"
    assert job["env"]["EVENT_NAME"] == "${{ github.event_name }}"
    assert job["permissions"] == {"contents": "read"}
    assert workflow.get("permissions") == {}

    checkout = next(
        step
        for step in job["steps"]
        if step.get("name") == "Check out merge-group tip for trusted diff metrics"
    )
    assert checkout["if"] == "github.event_name == 'merge_group'"
    assert "actions/checkout@" in checkout["uses"]

    script = next(
        step
        for step in job["steps"]
        if step.get("name") == "Require a reviewable change"
    )["run"]
    assert '"${EVENT_NAME}" == "merge_group"' in script
    assert 'git diff --numstat "${BASE_SHA}" "${HEAD_SHA}"' in script
    assert 'git diff --name-only "${BASE_SHA}" "${HEAD_SHA}"' in script
    assert "github.event.pull_request.head" not in source
