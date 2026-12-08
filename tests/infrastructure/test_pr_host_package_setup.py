"""Execute host-package setup with inert commands; never invoke apt or sudo."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


SETUP_DIR = ROOT / ".github/actions/common-setup"
OUTER_TIMEOUT = "timeout -k 10 480 bash"


def _apt_step() -> dict:
    action = yaml.safe_load((SETUP_DIR / "action.yml").read_text())
    return next(
        step
        for step in action["runs"]["steps"]
        if "APT_PACKAGES" in step.get("env", {})
    )


def _run(tmp_path: Path, event: str, layout: str = "deb822", **overrides: str):
    step = _apt_step()
    commands = tmp_path / "commands"
    commands.mkdir()
    calls = tmp_path / "apt-calls"
    etc = tmp_path / "etc-apt"
    (etc / "sources.list.d").mkdir(parents=True)
    # Runner-like layout: Ubuntu archive plus a third-party repo to skip.
    (etc / "sources.list.d/microsoft-prod.list").write_text(
        "deb https://packages.microsoft.com/ubuntu/24.04/prod noble main\n"
    )
    if layout == "deb822":
        (etc / "sources.list").write_text("# Ubuntu sources moved to ubuntu.sources\n")
        (etc / "sources.list.d/ubuntu.sources").write_text(
            "Types: deb\nURIs: http://archive.ubuntu.com/ubuntu/\nSuites: noble\n"
            "Components: main universe\n"
        )
    elif layout == "one-line":
        (etc / "sources.list").write_text(
            "deb http://archive.ubuntu.com/ubuntu/ jammy main universe\n"
        )
    for name, source in {
        "dpkg-query": """#!/bin/bash
if [[ ${QUERY_FAIL:-} == yes || ${!#} == "${MISSING_PACKAGE:-}" ]]; then exit 1; fi
printf '%s' "${PACKAGE_STATUS:-install ok installed}"
""",
        # Inert sudo: record the privileged command, then run it unprivileged.
        "sudo": """#!/bin/bash
printf 'sudo %s\\n' "$*" >> "$APT_CALLS"
exec "$@"
""",
        # Inert apt-get: record args and which source files apt would read.
        "apt-get": """#!/bin/bash
printf 'apt-get %s\\n' "$*" >> "$APT_CALLS"
for arg in "$@"; do
  if [[ $arg == Dir::Etc::sourceparts=* ]]; then
    printf 'sourceparts: %s\\n' "$(ls "${arg#*=}" | tr '\\n' ' ')" >> "$APT_CALLS"
  fi
done
if [[ ${FAIL_UPDATE:-} == yes && "$*" == *" update "* ]]; then exit 42; fi
""",
    }.items():
        path = commands / name
        path.write_text(source)
        path.chmod(0o700)
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step["run"]],
        env={
            "PATH": f"{commands}:{os.defpath}",
            "GITHUB_EVENT_NAME": event,
            "GITHUB_ACTION_PATH": str(SETUP_DIR),
            "APT_ETC": str(etc),
            "APT_PACKAGES": "zsh libnss3-tools",
            "APT_OPTS": "-o Acquire::Retries=3",
            "APT_CALLS": str(calls),
            **overrides,
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    return result, calls.read_text().splitlines() if calls.exists() else [], etc


def _apt_calls(calls: list[str]) -> list[str]:
    return [call for call in calls if call.startswith("apt-get ")]


def test_pr_uses_installed_packages_without_contacting_apt(tmp_path: Path):
    result, calls, _ = _run(tmp_path, "pull_request")
    assert result.returncode == 0, result.stderr
    assert calls == []


@pytest.mark.parametrize("event", ["workflow_dispatch", "push"])
def test_non_pr_setup_retains_update_and_install(tmp_path: Path, event: str):
    result, calls, _ = _run(tmp_path, event)
    assert result.returncode == 0, result.stderr
    assert calls[0] == (
        f"sudo {OUTER_TIMEOUT} {SETUP_DIR}/apt-install.sh "
        "-o Acquire::Retries=3 zsh libnss3-tools"
    )
    apt = _apt_calls(calls)
    assert len(apt) == 2
    assert apt[0].startswith(
        "apt-get -o Acquire::Retries=3 -o Dir::Etc::sourcelist=/dev/null "
    )
    assert apt[0].endswith(" update -qq")
    assert apt[1].endswith(" install -y --no-install-recommends zsh libnss3-tools")
    # Only the Ubuntu archive is read; the third-party repo is never fetched.
    assert calls.count("sourceparts: ubuntu.sources ") == 2


def test_one_line_sources_layout_uses_only_sources_list(tmp_path: Path):
    result, calls, etc = _run(tmp_path, "push", layout="one-line")
    assert result.returncode == 0, result.stderr
    apt = _apt_calls(calls)
    assert len(apt) == 2
    for call in apt:
        assert f" -o Dir::Etc::sourcelist={etc}/sources.list " in call
    assert calls.count("sourceparts: ") == 2


def test_missing_ubuntu_sources_fails_before_apt(tmp_path: Path):
    result, calls, _ = _run(tmp_path, "push", layout="none")
    assert result.returncode == 1
    assert _apt_calls(calls) == []
    assert "no Ubuntu apt sources found" in result.stderr
    assert "::error::apt update/install from the Ubuntu archive failed" in result.stdout


def test_apt_keeps_stall_retries_and_one_bounded_outer_timeout():
    step = _apt_step()
    assert step["env"]["APT_OPTS"] == (
        "-o Acquire::Retries=3 -o Acquire::http::Timeout=30 "
        "-o Acquire::https::Timeout=30"
    )
    assert step["run"].count(OUTER_TIMEOUT) == 1
    assert "continue-on-error" not in step


@pytest.mark.parametrize(
    "overrides",
    [
        {"MISSING_PACKAGE": "libnss3-tools"},
        {"QUERY_FAIL": "yes"},
        {"PACKAGE_STATUS": "deinstall ok config-files"},
    ],
)
def test_pr_falls_back_when_any_package_is_not_confirmed_installed(
    tmp_path: Path, overrides: dict[str, str]
):
    result, calls, _ = _run(tmp_path, "pull_request", **overrides)
    assert result.returncode == 0, result.stderr
    apt = _apt_calls(calls)
    assert len(apt) == 2
    assert apt[0].endswith(" update -qq")
    assert apt[1].endswith(" zsh libnss3-tools")


def test_failed_update_is_not_ignored_or_followed_by_install(tmp_path: Path):
    result, calls, _ = _run(
        tmp_path, "pull_request", QUERY_FAIL="yes", FAIL_UPDATE="yes"
    )
    assert result.returncode == 1
    assert "::error::apt update/install from the Ubuntu archive failed" in result.stdout
    apt = _apt_calls(calls)
    assert len(apt) == 1 and apt[0].endswith(" update -qq")


def test_frontend_requests_only_its_host_dependency():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/pull_request_checks.yml").read_text()
    )
    setup = next(
        step
        for step in workflow["jobs"]["web"]["steps"]
        if step.get("uses") == "./.github/actions/common-setup"
    )
    assert setup["with"]["apt-packages"] == "zsh"
