"""Pinned inputs and the shared production-checks receipt grammar."""

import base64
import hashlib
import json
import re
import secrets
import subprocess
import zlib
from pathlib import Path
from typing import Any, cast

import runner

PACKAGE = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE.parents[1]
REVIEWED_SOURCE = "cf67a63129426c558b84559618822a6b59e7cdba"
PACKAGE_SHA = "fcb87511a30b5a649dfe5fa7dc3c4003aac18374ee6b2e47ee084d4dc395300a"
RUNNER_SHA = "bbd6cfc587069118375c40126f28652324b653630ea28ceec33de9b61a356ecc"
BOOTSTRAP_SHA = "098d28add0a2e0d08400abab0cec2bd38a25193bce958d12fe07b5be3e08c92d"
IMAGE = (
    "cosmaneuraprodregistry.azurecr.io/cosmaneura/cosmaneura@sha256:"
    "877fe96e9b43297be2ac479ef939c5e47476229fc867062ad0fda2bd1a50fac6"
)
PRODUCTION_JOB = "cosmaneura-prod-migrate"
SELECTORS = ("database-url", "database-url-v2")
CHECKS_WORKFLOW = "run_production_checks.yml"
G2 = (
    '{"abort_counts":{"practice_conflicts":0,"reused_uuids":0,"zero_uuids":0},'
    '"e78845cecca6_would_abort":false,"is_ancestor_of_repository_head":true,'
    '"migration_head":"49126bf99c72","pending_migrations":["ddd6261fa36f","e78845cecca6",'
    '"69bad2e072e2","b38d5a410e49","c764298c7590","5f3c9a1e7b24","5708b4399768"],'
    '"provider_practice_authority_null_practice_id_count":0,"refusal_reasons":["pending_migrations"],'
    '"repository_head":"5708b4399768","scope":"core"}'
)


class Stop(Exception):
    """Only source-defined diagnostic codes may be passed to this exception."""


def require(condition, code):
    if not condition:
        raise Stop(code)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def exact_sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value)


def execution_name(value, job):
    return isinstance(value, str) and re.fullmatch(
        re.escape(job) + r"-[a-z0-9]{1,40}", value
    )


def git(*args):
    return subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), *args], stderr=subprocess.DEVNULL
    )


def verify_package():
    manifest = (PACKAGE / "SHA256SUMS").read_bytes()
    require(sha256(manifest) == PACKAGE_SHA, "package_manifest_pin")
    for line in manifest.decode().splitlines():
        digest, path = line.split("  ./", 1)
        require(sha256((PACKAGE / path).read_bytes()) == digest, "package_file_pin")
    require(sha256((PACKAGE / "runner.py").read_bytes()) == RUNNER_SHA, "runner_pin")
    bootstrap = (PACKAGE / "bootstrap-args.txt").read_bytes()
    require(
        sha256(bootstrap) == BOOTSTRAP_SHA and RUNNER_SHA.encode() in bootstrap,
        "bootstrap_pin",
    )
    require(
        (PACKAGE / "candidate-access-counts.sql").read_bytes()
        == runner.ACCESS_SQL.encode(),
        "sql_pin",
    )
    runner.self_check()


def candidate_bundle(candidate):
    require(exact_sha(candidate), "candidate_sha")
    names = git("ls-tree", "-rz", "--name-only", candidate, "--", "migrations/versions")
    paths = [path.decode() for path in names.split(b"\0") if path.endswith(b".py")]
    require(
        len(paths) == 97
        and all(
            re.fullmatch(r"migrations/versions/[A-Za-z0-9_]+\.py", path)
            for path in paths
        ),
        "migration_paths",
    )
    migrations = {path: git("show", f"{candidate}:{path}").decode() for path in paths}
    require(
        runner.manifest_of(migrations) == runner.EXPECT_MIGRATIONS_MANIFEST,
        "migration_manifest",
    )
    scripts = {
        path: git("show", f"{candidate}:{path}").decode()
        for path in runner.EXPECT_SCRIPTS
    }
    for path, digest in runner.EXPECT_SCRIPTS.items():
        require(sha256(scripts[path].encode()) == digest, "script_pin")
    return scripts, migrations


def encode(data):
    return base64.b64encode(zlib.compress(data, 9)).decode("ascii")


def encoded_inputs(candidate):
    scripts, migrations = candidate_bundle(candidate)
    # Unique execution correlation carried as legal JSON whitespace. The decoded
    # mapping still contains only the two reviewed scripts and no extra key.
    nonce = "".join(
        "\t" if bit == "1" else " " for bit in f"{secrets.randbits(128):0128b}"
    )
    return {
        "CORE_RUNNER_Z": encode((PACKAGE / "runner.py").read_bytes()),
        "CORE_BUNDLE_Z": encode((nonce + json.dumps({"scripts": scripts})).encode()),
        "CORE_MIGRATIONS_Z": encode(json.dumps(migrations).encode()),
    }


MARKER_COUNT = 18
# Per-line index from bootstrap (0) and runner emit (1..). Fail closed on any
# gap, duplicate, missing, or malformed index before the marker grammar runs.
SEQ_LINE = re.compile(r"([0-9]{1,2}):(.+)")


def order_markers(lines):
    """Order sequenced log lines into the exact 0..17 marker stream.

    Each input line must be ``N:payload`` with unique contiguous indexes
    ``0..17``. Never drops, repairs, or invents a line.
    """
    require(
        type(lines) is list and all(type(line) is str for line in lines),
        "incomplete_or_extra_log",
    )
    require(len(lines) == MARKER_COUNT, "incomplete_or_extra_log")
    ordered: list[str | None] = [None] * MARKER_COUNT
    seen: set[int] = set()
    for line in cast(list[str], lines):
        match = SEQ_LINE.fullmatch(line)
        if match is None:
            raise Stop("invalid_log_marker")
        index = int(match.group(1))
        require(0 <= index < MARKER_COUNT and index not in seen, "invalid_log_marker")
        seen.add(index)
        ordered[index] = match.group(2)
    require(seen == set(range(MARKER_COUNT)), "invalid_log_marker")
    require(ordered[-1] == "RUN_DONE=1", "invalid_log_marker")
    return cast(list[str], ordered)


def markers_complete(lines):
    """True when the burst is a valid sequenced 0..17 set ending in RUN_DONE."""
    try:
        order_markers(lines)
    except Stop:
        return False
    return True


def parse_markers(lines):
    """Check the whole stream, including malformed, extra and duplicate records."""
    g2_index = 4
    prefix = ["RUNNER_SHA_OK=1", "RUN_START=1", "BUNDLE_VERIFIED=97"]
    bits = {"prefer": "0", "ca_file": "[01]"}
    shape = "URL_SHAPE=" + ",".join(
        f"{key}:{bits.get(key, '1')}" for key in runner.SHAPE_KEYS
    )
    require(
        type(lines) is list
        and len(lines) == 18
        and all(type(line) is str for line in lines),
        "incomplete_or_extra_log",
    )
    lines = cast(list[str], lines)
    require(lines[:3] == prefix and re.fullmatch(shape, lines[3]), "invalid_log_marker")
    require(lines[g2_index].startswith("PRECHECK_JSON="), "invalid_log_marker")
    precheck_exit = lines[g2_index + 1]
    require(
        precheck_exit in {"PRECHECK_EXIT=0", "PRECHECK_EXIT=1"}
        and lines[6] == "ACCESS_LOCK_TIMEOUT_MS=4000"
        and lines[-2:] == ["ACCESS_ROWS=9", "RUN_DONE=1"],
        "invalid_log_marker",
    )
    counts = {}
    for label, line in zip(runner.ACCESS_LABELS, lines[7:-2], strict=True):
        match = re.fullmatch(r"ACCESS_COUNT=" + label + r",([0-9]{1,19})", line)
        if match is None:
            raise Stop("invalid_access_marker")
        count = int(match[1])
        require(count <= 9223372036854775807, "invalid_access_marker")
        counts[label] = count
    shape_match = (
        "match"
        if precheck_exit == "PRECHECK_EXIT=1"
        and lines[g2_index] == f"PRECHECK_JSON={G2}"
        else "differs"
    )
    return counts, shape_match


def receipt_header(candidate, run_id, execution, selector) -> dict[str, Any]:
    return {
        "version": 1,
        "source": "production",
        "candidate_sha": candidate,
        "workflow_sha": candidate,
        "reviewed_source_sha": REVIEWED_SOURCE,
        "migration_manifest": runner.EXPECT_MIGRATIONS_MANIFEST,
        "package_sha256": PACKAGE_SHA,
        "run_id": run_id,
        "run_attempt": 1,
        "execution": execution,
        "selector": selector,
        "image": IMAGE,
        "runner_sha256": RUNNER_SHA,
        "status": "Succeeded",
    }


def verify_receipt(receipt, candidate, run_id):
    execution, selector = receipt.get("execution"), receipt.get("selector")
    require(
        execution_name(execution, PRODUCTION_JOB) and selector in SELECTORS,
        "receipt_identity",
    )
    expected = receipt_header(candidate, run_id, execution, selector)
    counts = receipt.get("access_counts")
    require(
        type(counts) is dict
        and tuple(counts) == runner.ACCESS_LABELS
        and all(
            type(value) is int and 0 <= value <= 9223372036854775807
            for value in counts.values()
        ),
        "receipt_counts",
    )
    template_digest = receipt.get("template_sha256")
    timeout = receipt.get("replica_timeout_seconds")
    require(
        isinstance(template_digest, str)
        and re.fullmatch(r"[0-9a-f]{64}", template_digest)
        and type(timeout) is int
        and timeout > 0,
        "receipt_template",
    )
    preflight = receipt.get("preflight")
    require(
        isinstance(preflight, dict)
        and preflight.keys()
        == {
            "list_executions",
            "show_execution",
            "no_prior_execution",
            "query_workspace",
        }
        and all(type(value) is bool for value in preflight.values())
        and preflight["list_executions"]
        and preflight["query_workspace"]
        and preflight["show_execution"] == (not preflight["no_prior_execution"]),
        "receipt_contract",
    )
    expected.update(
        template_unchanged=True,
        template_sha256=template_digest,
        retry_limit=0,
        replica_timeout_seconds=timeout,
        execution_count=1,
        g2_shape="match",
        access_counts=counts,
        preflight=preflight,
    )
    # Canonical serialization also distinguishes booleans from integers.
    require(json.dumps(receipt) == json.dumps(expected), "receipt_contract")
