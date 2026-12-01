from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]

DIRENV_VERSION = "2.37.1"
DIRENV_LINUX_AMD64_SHA256 = (
    "1f1b93dd6f38523fde26dfac96151ef9d31a374e3005cd3345fb93555ae0c9b5"
)
DIRENV_LINUX_ARM64_SHA256 = (
    "2a9cef8d73521d6a3ec3f2871c4b747b8c4cc038628c1b57a7efa42b393a2d82"
)
VERIFY_SCRIPT = 'bash "${GITHUB_WORKSPACE}/scripts/verify_pinned_direnv.sh"'
COMMON_SETUP = "./.github/actions/common-setup"
MISE_ACTION_PREFIX = "jdx/mise-action@"
DIRENV_LOAD_PREFIX = "iloveitaly/github-action-direnv-load-and-mask@"


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def _step_uses(step: object) -> str:
    if not isinstance(step, dict):
        return ""
    uses = step.get("uses")
    return uses if isinstance(uses, str) else ""


def _step_run(step: object) -> str:
    if not isinstance(step, dict):
        return ""
    run = step.get("run")
    return run if isinstance(run, str) else ""


def test_common_setup_verifies_pinned_direnv_after_mise() -> None:
    common_setup = _read(".github/actions/common-setup/action.yml")
    verifier = _read("scripts/verify_pinned_direnv.sh")
    tool_versions = _read(".tool-versions")

    assert f"direnv {DIRENV_VERSION}" in tool_versions
    assert f'DIRENV_VERSION="{DIRENV_VERSION}"' in verifier
    assert f'DIRENV_LINUX_AMD64_SHA256="{DIRENV_LINUX_AMD64_SHA256}"' in verifier
    assert f'DIRENV_LINUX_ARM64_SHA256="{DIRENV_LINUX_ARM64_SHA256}"' in verifier
    assert "github.com/direnv/direnv/releases/download/v${DIRENV_VERSION}" in verifier
    assert "github.com/direnv/direnv/releases/tag/v2.37.1" in verifier
    assert "sha256sum --check --strict" in verifier
    assert 'DIRENV_MAX_ATTEMPTS="${DIRENV_MAX_ATTEMPTS:-3}"' in verifier
    assert "Verified direnv ${DIRENV_VERSION} checksum sha256:" in verifier
    assert "Failed to install a checksum-verified direnv" in verifier

    assert "uses: jdx/mise-action@" in common_setup
    assert "Verify pinned direnv checksum" in common_setup
    assert VERIFY_SCRIPT in common_setup
    assert common_setup.index("uses: jdx/mise-action@") < common_setup.index(
        "Verify pinned direnv checksum"
    )
    assert common_setup.index("Verify pinned direnv checksum") < common_setup.index(
        "uses: iloveitaly/github-action-direnv-load-and-mask@"
    )


def test_staging_candidate_jobs_verify_direnv_after_mise() -> None:
    workflow = yaml.safe_load(_read(".github/workflows/deploy_staging_candidate.yml"))
    jobs = workflow["jobs"]
    mise_jobs: list[str] = []

    for job_id, job in jobs.items():
        steps = job.get("steps") or []
        uses_common_setup = False
        mise_indexes: list[int] = []
        verify_indexes: list[int] = []
        direnv_indexes: list[int] = []

        for index, step in enumerate(steps):
            uses = _step_uses(step)
            run = _step_run(step)
            if uses == COMMON_SETUP or uses.endswith("/common-setup"):
                uses_common_setup = True
                # common-setup installs mise, verifies direnv, then loads env.
                mise_indexes.append(index)
                verify_indexes.append(index)
                direnv_indexes.append(index)
            if uses.startswith(MISE_ACTION_PREFIX):
                mise_indexes.append(index)
            if "scripts/verify_pinned_direnv.sh" in run:
                verify_indexes.append(index)
            if uses.startswith(DIRENV_LOAD_PREFIX):
                direnv_indexes.append(index)

        if not mise_indexes:
            continue

        mise_jobs.append(job_id)
        assert verify_indexes, f"{job_id} runs mise but never verifies pinned direnv"
        assert direnv_indexes, (
            f"{job_id} runs mise but never loads direnv "
            "(unexpected staging candidate setup shape)"
        )
        # common-setup covers mise+verify+direnv in one step (same index).
        # Inline mise jobs must place verify strictly between mise and load.
        assert min(mise_indexes) <= min(verify_indexes), (
            f"{job_id} must verify pinned direnv after mise"
        )
        assert min(verify_indexes) <= min(direnv_indexes), (
            f"{job_id} must verify pinned direnv before direnv-load"
        )
        if not uses_common_setup:
            assert min(mise_indexes) < min(verify_indexes) < min(direnv_indexes), (
                f"{job_id} must run verify_pinned_direnv.sh between mise and "
                "direnv-load"
            )

    assert mise_jobs, "expected staging candidate jobs that install mise"
    for required in ("backend-quality", "backend-tests", "web"):
        assert required in mise_jobs


def test_verify_pinned_direnv_self_check_rejects_wrong_hash() -> None:
    result = subprocess.run(
        [
            "bash",
            str(ROOT / "scripts/verify_pinned_direnv.sh"),
            "--assert-rejects-wrong-hash",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "wrong hash rejected" in result.stdout


def test_verify_pinned_direnv_rejects_corrupt_installed_binary(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "home"
    install_dir = home / ".local/share/mise/installs/direnv/2.37.1"
    install_dir.mkdir(parents=True)
    corrupt = install_dir / "direnv"
    corrupt.write_text('<?xml version="1.0" encoding="utf-8"?>\n', encoding="utf-8")
    corrupt.chmod(0o755)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DIRENV_MAX_ATTEMPTS", "1")
    # Point curl at a non-resolving host so the repair path fails after the
    # local corrupt binary is rejected; we only need the loud checksum failure.
    monkeypatch.setenv(
        "PATH", f"{tmp_path / 'empty-bin'}:{Path('/usr/bin')}:{Path('/bin')}"
    )
    (tmp_path / "empty-bin").mkdir()

    # Replace curl with a stub that writes another corrupt body so the retry
    # path also fails the pinned checksum.
    curl_stub = tmp_path / "empty-bin" / "curl"
    curl_stub.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'output=""\n'
        "while [[ $# -gt 0 ]]; do\n"
        '  case "$1" in\n'
        '    --output|-o) output="$2"; shift 2 ;;\n'
        "    *) shift ;;\n"
        "  esac\n"
        "done\n"
        'printf \'<?xml version="1.0" encoding="utf-8"?>\\n\' >"$output"\n',
        encoding="utf-8",
    )
    curl_stub.chmod(0o755)

    result = subprocess.run(
        ["bash", str(ROOT / "scripts/verify_pinned_direnv.sh")],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "failed checksum verification" in result.stderr
    assert "Failed to install a checksum-verified direnv 2.37.1" in result.stderr
    assert DIRENV_LINUX_AMD64_SHA256 in result.stderr
