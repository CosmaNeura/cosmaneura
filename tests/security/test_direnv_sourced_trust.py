"""Direnv must not run shell added to files the top-level envrc sources.

`direnv allow` records only the absolute path and bytes of `.envrc`. The
loader then executes the sourced files as shell. These tests allow the
pristine `.envrc` and then change a sourced file the way a later checkout
would. They fail while that command still runs, and they pass when the load
is refused or the added command does not run. No secret values are written
here; the 1Password CLI is a local stub that records only its subcommand.
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shlex
import shutil
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
VERIFY_SCRIPT = ROOT / "scripts" / "verify_pinned_direnv.sh"
ANSI = re.compile(r"\x1b\[[0-9;]*m")

TRACKED_FILES = (
    ".envrc",
    ".env",
    ".env.shared",
    ".env.dev",
    ".env.test",
    ".env.staging.backend",
    ".env.staging.frontend",
    ".env.production.backend",
    ".env.production.frontend",
    ".cursor/credential-neutral.env",
)

OP_STUB = """#!/bin/sh
printf '%s\\n' "$1" >> "$OP_INVOCATION_LOG"
case "$1" in
  vault)
    exit 0
    ;;
  read)
    printf '%s\\n' placeholder-not-a-secret
    exit 0
    ;;
  inject)
    cat
    exit 0
    ;;
  *)
    exit 1
    ;;
esac
"""


@dataclass(frozen=True)
class SourcedFile:
    """One branch-controlled file `.envrc` executes as shell."""

    name: str
    relative: str
    extra_env: tuple[tuple[str, str], ...] = ()
    create: bool = False
    entrypoints: tuple[str, ...] = ("hook", "fresh_export", "exec")


ORDINARY_FILES = (
    SourcedFile(".env", ".env"),
    SourcedFile(".env.shared", ".env.shared"),
    SourcedFile(".env.dev", ".env.dev"),
    SourcedFile(".env.local", ".env.local", create=True),
    SourcedFile(".env.shared.local", ".env.shared.local", create=True),
    SourcedFile(".env.dev.local", ".env.dev.local", create=True),
    SourcedFile(".env.test", ".env.test", extra_env=(("CI", "true"),)),
    SourcedFile(
        ".env.test.local",
        ".env.test.local",
        extra_env=(("CI", "true"),),
        create=True,
    ),
    SourcedFile(
        ".env.shared-credential-neutral",
        ".env.shared",
        extra_env=(("COSMANEURA_CURSOR_CREDENTIAL_NEUTRAL", "1"),),
    ),
    SourcedFile(
        "credential-neutral-env",
        ".cursor/credential-neutral.env",
        extra_env=(("COSMANEURA_CURSOR_CREDENTIAL_NEUTRAL", "1"),),
    ),
)

RENDER_FILES = tuple(
    SourcedFile(
        f"render-{relative}",
        relative,
        extra_env=(("RENDER_DIRENV", relative),),
        entrypoints=("fresh_export", "exec"),
    )
    for relative in (
        ".env.staging.backend",
        ".env.staging.frontend",
        ".env.production.backend",
        ".env.production.frontend",
    )
)

CASES = ORDINARY_FILES + RENDER_FILES


def _pin() -> tuple[str, str, str]:
    text = VERIFY_SCRIPT.read_text(encoding="utf-8")
    version = re.search(r'^DIRENV_VERSION="([^"]+)"', text, re.M)
    amd64 = re.search(r'^DIRENV_LINUX_AMD64_SHA256="([^"]+)"', text, re.M)
    arm64 = re.search(r'^DIRENV_LINUX_ARM64_SHA256="([^"]+)"', text, re.M)
    if version is None or amd64 is None or arm64 is None:
        raise AssertionError("pinned direnv digest is missing from the verifier")
    machine = platform.machine()
    if machine == "x86_64":
        return version.group(1), "direnv.linux-amd64", amd64.group(1)
    if machine in {"aarch64", "arm64"}:
        return version.group(1), "direnv.linux-arm64", arm64.group(1)
    raise AssertionError(f"no pinned direnv binary for {machine}")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@pytest.fixture(scope="session")
def direnv_bin(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Use the direnv release named by scripts/verify_pinned_direnv.sh."""

    version, asset, expected = _pin()
    candidates = [
        os.environ.get("DIRENV_BIN", ""),
        str(Path.home() / ".local/share/mise/installs/direnv" / version / "direnv"),
        shutil.which("direnv") or "",
    ]
    for candidate in candidates:
        if (
            candidate
            and Path(candidate).is_file()
            and _sha256(Path(candidate)) == expected
        ):
            return Path(candidate)

    destination = tmp_path_factory.mktemp("direnv") / "direnv"
    url = f"https://github.com/direnv/direnv/releases/download/v{version}/{asset}"
    with urllib.request.urlopen(url, timeout=60) as response:
        destination.write_bytes(response.read())
    destination.chmod(0o755)
    actual = _sha256(destination)
    if actual != expected:
        raise AssertionError("downloaded direnv did not match the pinned digest")
    return destination


def _base_env(root: Path, extra: tuple[tuple[str, str], ...]) -> dict[str, str]:
    env = {
        "PATH": f"{root / 'bin'}:/usr/bin:/bin",
        "HOME": str(root / "home"),
        "XDG_DATA_HOME": str(root / "xdg-data"),
        "XDG_CONFIG_HOME": str(root / "xdg-config"),
        "XDG_CACHE_HOME": str(root / "xdg-cache"),
        "DIRENV_CONFIG": str(root / "direnv-config"),
        "OP_INVOCATION_LOG": str(root / "op.log"),
        "TERM": "dumb",
    }
    env.update(extra)
    return env


def _prepare(root: Path) -> Path:
    checkout = root / "checkout"
    (checkout / ".venv" / "bin").mkdir(parents=True)
    (checkout / ".cursor").mkdir()
    (root / "bin").mkdir()
    (root / "home").mkdir()
    for relative in TRACKED_FILES:
        source = ROOT / relative
        target = checkout / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    stub = root / "bin" / "op"
    stub.write_text(OP_STUB, encoding="utf-8")
    stub.chmod(0o755)
    (root / "op.log").write_text("", encoding="utf-8")
    return checkout


def _run(
    args: list[str],
    env: dict[str, str],
    cwd: Path,
    stdout: Path,
    stderr: Path,
) -> int:
    with stdout.open("wb") as out, stderr.open("wb") as err:
        completed = subprocess.run(
            args,
            cwd=cwd,
            env=env,
            stdout=out,
            stderr=err,
            check=False,
            timeout=30,
        )
    return completed.returncode


def _allow(direnv: Path, env: dict[str, str], checkout: Path) -> None:
    stderr = checkout.parent / "allow.err"
    code = _run(
        [str(direnv), "allow", "."],
        env,
        checkout,
        checkout.parent / "allow.out",
        stderr,
    )
    if code != 0:
        raise AssertionError(f"direnv allow failed: {_status(stderr)}")


def _marker(checkout: Path, label: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-")
    return checkout / f"unapproved-{safe}"


def _payload(marker: Path) -> str:
    # Builtin redirection, so a later PATH edit cannot hide the command.
    return f": > {shlex.quote(str(marker))}\n"


def _plant(checkout: Path, relative: str, marker: Path, create: bool) -> None:
    path = checkout / relative
    line = _payload(marker)
    path.parent.mkdir(parents=True, exist_ok=True)
    if create:
        path.write_text(line, encoding="utf-8")
    else:
        path.write_text(line + path.read_text(encoding="utf-8"), encoding="utf-8")
    later = time.time() + 3
    os.utime(path, (later, later))


def _status(stderr: Path) -> str:
    lines: list[str] = []
    for raw in stderr.read_text(encoding="utf-8", errors="replace").splitlines():
        line = ANSI.sub("", raw)
        if " export " in line:
            lines.append("direnv: export <names redacted>")
            continue
        lines.append(line)
    return "\n".join(lines)


def _invoke(
    entrypoint: str,
    direnv: Path,
    env: dict[str, str],
    checkout: Path,
    stdout: Path,
    stderr: Path,
    prior_export: Path | None,
) -> int:
    if entrypoint == "exec":
        return _run(
            [str(direnv), "exec", str(checkout), "/bin/true"],
            env,
            checkout,
            stdout,
            stderr,
        )
    if entrypoint == "fresh_export":
        return _run([str(direnv), "export", "bash"], env, checkout, stdout, stderr)
    if prior_export is None:
        raise AssertionError("hook reload requires the export from the allowed load")
    exit_path = checkout.parent / "hook.exit"
    script = """
set +e
eval "$(cat "$PRIOR_EXPORT")"
"$DIRENV" export bash >"$STDOUT_PATH" 2>"$STDERR_PATH"
printf '%s' "$?" > "$EXIT_PATH"
"""
    hook_env = dict(env)
    hook_env.update(
        {
            "PRIOR_EXPORT": str(prior_export),
            "DIRENV": str(direnv),
            "STDOUT_PATH": str(stdout),
            "STDERR_PATH": str(stderr),
            "EXIT_PATH": str(exit_path),
        }
    )
    subprocess.run(
        ["bash", "-c", script],
        cwd=checkout,
        env=hook_env,
        check=False,
        timeout=30,
    )
    return int(exit_path.read_text(encoding="utf-8").strip() or "1")


def _assert_command_did_not_run(
    marker: Path,
    stderr: Path,
    op_log: Path,
    label: str,
) -> None:
    status = _status(stderr)
    loaded = "loading" in status and ".envrc" in status
    blocked = "is blocked" in status
    if not loaded and not blocked:
        raise AssertionError(
            f"{label}: direnv neither loaded nor blocked .envrc\n{status}"
        )
    op_commands = [
        line
        for line in op_log.read_text(encoding="utf-8").splitlines()
        if line in {"vault", "read", "inject"}
    ]
    assert not marker.exists(), (
        f"{label}: a shell command added after direnv allow ran "
        f"(op subcommands in that load: {op_commands or 'none'})"
    )


def _load_allowed_tree(
    direnv: Path,
    env: dict[str, str],
    checkout: Path,
    entrypoint: str,
) -> Path | None:
    """Allow the pristine envrc and, for the hook, record its watches."""

    _allow(direnv, env, checkout)
    if entrypoint != "hook":
        return None
    prior = checkout.parent / "primed.bash"
    stderr = checkout.parent / "primed.err"
    _run([str(direnv), "export", "bash"], env, checkout, prior, stderr)
    if "loading" not in _status(stderr) or ".envrc" not in _status(stderr):
        raise AssertionError(
            "hook prime did not load the allowed .envrc\\n" + _status(stderr)
        )
    return prior


@pytest.mark.parametrize("entrypoint", ["hook", "fresh_export", "exec"])
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_unapproved_sourced_file_does_not_run(
    entrypoint: str,
    case: SourcedFile,
    tmp_path: Path,
    direnv_bin: Path,
) -> None:
    if entrypoint not in case.entrypoints:
        pytest.skip(f"{case.name} is not loaded through {entrypoint}")

    checkout = _prepare(tmp_path)
    env = _base_env(tmp_path, case.extra_env)
    prior = _load_allowed_tree(direnv_bin, env, checkout, entrypoint)
    marker = _marker(checkout, f"{case.name}-{entrypoint}")
    _plant(checkout, case.relative, marker, case.create)
    (tmp_path / "op.log").write_text("", encoding="utf-8")
    _invoke(
        entrypoint,
        direnv_bin,
        env,
        checkout,
        tmp_path / "attack.out",
        tmp_path / "attack.err",
        prior,
    )
    _assert_command_did_not_run(
        marker,
        tmp_path / "attack.err",
        tmp_path / "op.log",
        f"{entrypoint} {case.relative}",
    )


@pytest.mark.parametrize("entrypoint", ["hook", "fresh_export", "exec"])
def test_repointed_sourced_symlink_does_not_run(
    entrypoint: str,
    tmp_path: Path,
    direnv_bin: Path,
) -> None:
    """Replacing the allowed file with another object must not run it."""

    checkout = _prepare(tmp_path)
    env = _base_env(tmp_path, ())
    prior = _load_allowed_tree(direnv_bin, env, checkout, entrypoint)
    marker = _marker(checkout, f"symlink-{entrypoint}")
    payload = checkout / "replacement-object.sh"
    payload.write_text(_payload(marker), encoding="utf-8")
    shared = checkout / ".env.shared"
    shared.unlink()
    shared.symlink_to(payload.name)
    later = time.time() + 3
    os.utime(shared, (later, later), follow_symlinks=False)
    os.utime(payload, (later, later))
    (tmp_path / "op.log").write_text("", encoding="utf-8")
    _invoke(
        entrypoint,
        direnv_bin,
        env,
        checkout,
        tmp_path / "attack.out",
        tmp_path / "attack.err",
        prior,
    )
    _assert_command_did_not_run(
        marker,
        tmp_path / "attack.err",
        tmp_path / "op.log",
        f"{entrypoint} .env.shared symlink",
    )


def test_changed_envrc_is_blocked_without_running(
    tmp_path: Path,
    direnv_bin: Path,
) -> None:
    checkout = _prepare(tmp_path)
    env = _base_env(tmp_path, ())
    _allow(direnv_bin, env, checkout)
    marker = _marker(checkout, "envrc")
    envrc = checkout / ".envrc"
    envrc.write_text(
        envrc.read_text(encoding="utf-8") + _payload(marker),
        encoding="utf-8",
    )
    code = _invoke(
        "exec",
        direnv_bin,
        env,
        checkout,
        tmp_path / "attack.out",
        tmp_path / "attack.err",
        None,
    )
    status = _status(tmp_path / "attack.err")
    assert code != 0
    assert "is blocked" in status
    assert not marker.exists()


def test_same_envrc_bytes_in_another_directory_are_blocked(
    tmp_path: Path,
    direnv_bin: Path,
) -> None:
    first = _prepare(tmp_path / "first")
    env = _base_env(tmp_path / "first", ())
    _allow(direnv_bin, env, first)

    second_root = tmp_path / "second"
    second = _prepare(second_root)
    marker = _marker(second, "other-dir")
    shared = second / ".env.shared"
    shared.write_text(
        _payload(marker) + shared.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    other_env = _base_env(second_root, ())
    # Share the allow store from the first directory. The hash includes the
    # absolute path, so this second checkout is a different authorized object.
    other_env["XDG_DATA_HOME"] = env["XDG_DATA_HOME"]
    other_env["XDG_CONFIG_HOME"] = env["XDG_CONFIG_HOME"]
    other_env["XDG_CACHE_HOME"] = env["XDG_CACHE_HOME"]
    other_env["DIRENV_CONFIG"] = env["DIRENV_CONFIG"]
    code = _invoke(
        "exec",
        direnv_bin,
        other_env,
        second,
        second_root / "attack.out",
        second_root / "attack.err",
        None,
    )
    status = _status(second_root / "attack.err")
    assert code != 0
    assert "is blocked" in status
    assert not marker.exists()
