# fmt: off
"""Gates for Release verified candidate."""
from __future__ import annotations  # noqa: I001
import copy
import hashlib
import http.client
import json
import subprocess
import urllib.error
from pathlib import Path
from unittest import mock
import pytest
import yaml
from scripts import release_verified_candidate_ops as ops
from scripts import verify_release_verified_candidate as verify
ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/release_verified_candidate.yml"
ONE_TIME = ROOT / ".github/workflows/production_release_verified.yml"
ACTIONLINT = Path("/tmp/actionlint-bin/actionlint")
EXPECTED = "cosmaneuraprodregistry.azurecr.io/cosmaneura/cosmaneura@sha256:" + "c" * 64
OPS_SRC = (ROOT / "scripts/release_verified_candidate_ops.py").read_text()
def evidence(candidate="a" * 40, run_id=99):
    attempt = 1
    jobs = {
        "total_count": len(verify.REQUIRED_STAGING_JOBS),
        "jobs": [
            {
                "name": n, "status": "completed", "conclusion": "success",
                "run_id": run_id, "run_attempt": attempt, "head_sha": "b" * 40,
            }
            for n in sorted(verify.REQUIRED_STAGING_JOBS)
        ],
    }
    run = {
        "id": run_id, "name": verify.STAGING_WORKFLOW_NAME, "path": verify.STAGING_WORKFLOW,
        "event": "workflow_dispatch", "head_branch": "master", "head_sha": "b" * 40,
        "status": "completed", "conclusion": "success", "run_attempt": attempt,
        "repository": {"full_name": verify.REPOSITORY},
        "actor": {"login": "JohnClem"}, "triggering_actor": {"login": "JohnClem"},
    }
    arts = {"artifacts": [
        {"id": 1001, "name": f"canonical-staging-release-{candidate}-{run_id}-{attempt}", "expired": False},
        {"id": 1002, "name": f"canonical-staging-publication-{candidate}-{run_id}-{attempt}", "expired": False},
        {"id": 1003, "name": f"canonical-staging-attempt-{run_id}-{attempt}", "expired": False},
    ]}
    return run, arts, jobs
def bundle(payload, name):
    raw = json.dumps(payload, sort_keys=True).encode()
    return {name: raw, "SHA256SUMS": f"{hashlib.sha256(raw).hexdigest()}  {name}\n".encode()}
def files(candidate="a" * 40, digest="sha256:" + "c" * 64, run_id=99, attempt=1):
    rel = {"source_sha": candidate, "image": {"digest": digest}, "release_contract_result": "passed", "smoke": {"healthcheck": {"result": "passed"}}, "deployment_outcome": "success", "github": {"run_id": run_id, "run_attempt": attempt}}
    pub = {"source_sha": candidate, "image": {"digest": digest}, "publication_outcome": "success", "run_id": run_id, "run_attempt": attempt}
    return bundle(rel, "release.json"), bundle(pub, "publication.json")
def baseline_payload(*, running="aaaaaaaaaaaa", candidate="aaaaaaaaaaaa", migrate=None):
    migrate = running != candidate if migrate is None else migrate
    return {
        "resource_group": ops.RG,
        "running_source_sha": "b" * 40,
        "candidate_sha": "a" * 40,
        "schema_head_running": running,
        "schema_head_candidate": candidate,
        "migration_in_release": migrate,
        "migration_policy": ops.POLICY, "healthcheck_url": ops.HEALTH,
        "apps": {
            n: {"image": f"old@{n}", "latestReadyRevisionName": f"{n}-r1"}
            for n in ops.APPS
        },
    }
def test_staging_and_workflow_gates():
    verify.verify_staging_workflow_shards()
    # PR #1109 split synthetic capture from staging OIDC speech; release gate
    # must require both display names exactly as named in the staging workflow.
    staging_wf = yaml.safe_load(
        (ROOT / ".github/workflows/deploy_staging_candidate.yml").read_text()
    )
    assert staging_wf["jobs"]["synthetic-capture"]["name"] == (
        "Capture synthetic client recordings"
    )
    assert staging_wf["jobs"]["synthetic-speech"]["name"] == (
        "Staging synthetic Azure Speech"
    )
    assert {
        "Capture synthetic client recordings",
        "Staging synthetic Azure Speech",
    }.issubset(verify.REQUIRED_STAGING_JOBS)
    candidate, digest = "a" * 40, "sha256:" + "c" * 64
    run, arts, jobs = evidence(candidate)
    rel, pub = files(candidate, digest)
    with mock.patch.object(verify, "subprocess") as sp:
        sp.call.return_value = 0
        verify.verify_staging_run(
            run, arts, jobs, candidate, digest, github_sha="d" * 40,
            release_files=rel, publication_files=pub,
        )
    missing_jobs = copy.deepcopy(jobs)
    missing_jobs["jobs"] = [
        job for job in missing_jobs["jobs"]
        if job["name"] != "Capture synthetic client recordings"
    ]
    missing_jobs["total_count"] = len(missing_jobs["jobs"])
    with pytest.raises(ValueError, match="Staging jobs count mismatch"):
        verify.verify_staging_run(run, arts, missing_jobs, candidate, digest)
    bad = copy.deepcopy(run)
    bad["conclusion"] = "failure"
    with pytest.raises(ValueError, match="Staging provenance"):
        verify.verify_staging_run(bad, arts, jobs, candidate, digest)
    raw = WORKFLOW.read_text()
    wf = yaml.safe_load(raw)
    assert set(wf["jobs"]) == {"gate", "publish-and-deploy"}
    gate, publish = wf["jobs"]["gate"], wf["jobs"]["publish-and-deploy"]
    assert "environment" not in gate and publish["environment"] == "production"
    assert publish["permissions"]["id-token"] == "write"
    assert "severity-exit-code" not in raw and "--exit-code 1" in raw and "ref: ${{ inputs.candidate_sha }}" not in raw
    assert "GITHUB_WORKSPACE/.release-artifacts" not in raw and "$RUNNER_TEMP/release-artifacts" in raw
    assert "admit-schema" in raw and "PRODUCTION_SCHEMA_REVISION" not in raw + OPS_SRC
    assert not ONE_TIME.exists()
    names = [s.get("name") for s in publish["steps"]]
    assert names.index("Admit code-derived schema heads before publish") < names.index("Record current production digests and revisions before publish") < names.index("Publish scanned image with equivalent Core admission checks")
    assert names.index("Export scanned image archive for publish admission") < names.index(
        "Enable containerd image store before deep production pulls"
    ) < names.index("Admit code-derived schema heads before publish")
    positions = [
        raw.index(token)
        for token in (
            "Export scanned image archive for publish admission",
            'containerd-snapshotter":true',
            "sudo systemctl restart docker",
            "uses: docker/login-action@",
            "Admit code-derived schema heads before publish",
        )
    ]
    assert positions == sorted(set(positions))
def test_h10_artifacts_outside_checkout_keep_context_clean(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.check_call(["git", "init", "-q"], cwd=checkout)
    outside = tmp_path / "runner-temp" / "release-artifacts"
    outside.mkdir(parents=True)
    (outside / "scanned-production-image.tar").write_bytes(b"img")
    monkeypatch.chdir(checkout)
    assert subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard"], cwd=checkout
    ) == b""
    (checkout / ".release-artifacts").mkdir()
    (checkout / ".release-artifacts" / "leak").write_text("x")
    assert b".release-artifacts" in subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard"], cwd=checkout
    )
def test_allowlist_retirement_actionlint():
    import importlib.util
    import sys
    import urllib.request
    if not ACTIONLINT.is_file():
        ACTIONLINT.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(
            "https://github.com/rhysd/actionlint/releases/download/v1.7.7/actionlint_1.7.7_linux_amd64.tar.gz",
            ACTIONLINT.parent / "actionlint.tgz",
        )
        subprocess.check_call([
            "tar", "-xzf", str(ACTIONLINT.parent / "actionlint.tgz"),
            "-C", str(ACTIONLINT.parent), "actionlint",
        ])
        ACTIONLINT.chmod(0o755)
    assert ACTIONLINT.is_file(), "actionlint required at /tmp/actionlint-bin/actionlint"
    spec = importlib.util.spec_from_file_location("pcc", ROOT / "scripts/production_core_candidate.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.pop(0)
    ref = f"{mod.REPOSITORY}/{mod.RELEASE_VERIFIED_CANDIDATE_WORKFLOW}@refs/heads/master"
    assert ref in mod.ALLOWED_CONTEXT_WORKFLOW_REFS
    result = subprocess.run(
        [str(ACTIONLINT), "-shellcheck=", str(WORKFLOW)], cwd=ROOT,
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
@pytest.mark.parametrize(
    "exc",
    [
        urllib.error.URLError("boom"),
        TimeoutError("timeout"),
        http.client.RemoteDisconnected("remote"),
        http.client.BadStatusLine("bad"),
        ConnectionError("conn"),
        KeyError("properties"),
        subprocess.CalledProcessError(1, ["az"]),
    ],
)
def test_n1_verify_ready_exceptions_route_to_fail_and_rollback(tmp_path, monkeypatch, exc):
    baseline = tmp_path / "baseline.json"
    evidence = tmp_path / "evidence.json"
    baseline.write_text(json.dumps(baseline_payload()) + "\n")
    rolled = []
    monkeypatch.setattr(ops, "rollback", lambda path: rolled.append(path))
    def boom(*_a, **_k):
        raise exc
    ok = mock.MagicMock(
        __enter__=lambda s: s, __exit__=lambda *a: False, status=200,
        getcode=lambda: 200, read=lambda n=256: b"ok",
    )
    if isinstance(exc, (KeyError, subprocess.CalledProcessError)):
        monkeypatch.setattr(ops.urllib.request, "urlopen", lambda *a, **k: ok)
        monkeypatch.setattr(ops, "az_json", boom)
    else:
        monkeypatch.setattr(ops.urllib.request, "urlopen", boom)
    with pytest.raises(SystemExit):
        ops.verify_ready(EXPECTED, baseline, evidence)
    assert rolled == [baseline]
    assert evidence.is_file()
def test_equal_heads_rollback_runs_and_reports_all_failures(tmp_path, monkeypatch):
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps(baseline_payload()) + "\n")
    seen = []
    monkeypatch.setattr(ops, "app_image", lambda name: f"live@{name}")
    def fail_all(args, **_k):
        seen.append(args[args.index("-n") + 1])
        raise subprocess.CalledProcessError(1, args)
    monkeypatch.setattr(ops.subprocess, "check_call", fail_all)
    with pytest.raises(SystemExit) as raised:
        ops.rollback(baseline)
    assert raised.value.code == 1
    assert seen == list(ops.APPS)
def test_different_heads_rollback_refuses_and_leaves_image(tmp_path, monkeypatch):
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps(baseline_payload(running="aaaaaaaaaaaa", candidate="bbbbbbbbbbbb")) + "\n")
    calls = []
    monkeypatch.setattr(ops.subprocess, "check_call", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(ops, "app_image", lambda *_: pytest.fail("must not read live image"))
    with pytest.raises(SystemExit) as raised:
        ops.rollback(baseline)
    assert raised.value.code == 1
    assert calls == []
def test_equal_heads_skips_swap_when_already_at_baseline(tmp_path, monkeypatch):
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps(baseline_payload()) + "\n")
    monkeypatch.setattr(ops, "app_image", lambda name: f"old@{name}")
    calls = []
    monkeypatch.setattr(ops.subprocess, "check_call", lambda *a, **k: calls.append(a))
    ops.rollback(baseline)
    assert calls == []
def test_rollback_restores_all_apps_when_first_live_image_unreadable(tmp_path, monkeypatch):
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps(baseline_payload()) + "\n")
    first = ops.APPS[0]
    monkeypatch.setattr(ops, "app_image", lambda n: (_ for _ in ()).throw(subprocess.CalledProcessError(1, ["az"])) if n == first else f"live@{n}")
    restored = []
    monkeypatch.setattr(ops.subprocess, "check_call", lambda args, **_k: restored.append(args[args.index("-n") + 1]))
    ops.rollback(baseline)
    assert restored == list(ops.APPS) and restored[0] == first
def test_schema_refusal_before_publish_leaves_no_locked_tag(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTAINER_REGISTRY_HOST", ops.HOST)
    monkeypatch.setenv("SCANNED_IMAGE_ARCHIVE_SHA256", "a" * 64)
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    locked = []
    monkeypatch.setattr(ops, "admit_schema_before_publish", lambda *a, **k: ops.refuse("schema boom"))
    monkeypatch.setattr(ops.subprocess, "check_call", lambda *a, **k: locked.append(a))
    monkeypatch.setattr(ops, "run", lambda *a, **k: pytest.fail("no registry run"))
    cfg = tmp_path / "cfg.json"
    cfg.write_text("{}")
    archive = tmp_path / "img.tar"
    archive.write_bytes(b"x")
    with pytest.raises(SystemExit):
        ops.publish(cfg, "a" * 40, archive, schema_output=tmp_path / "schema.json")
    assert locked == []
def test_production_schema_revision_env_is_not_read(monkeypatch):
    monkeypatch.setenv("PRODUCTION_SCHEMA_REVISION", "cccccccccccc")
    assert "PRODUCTION_SCHEMA_REVISION" not in OPS_SRC
    monkeypatch.setattr(ops, "schema_head", lambda sha: "aaaaaaaaaaaa")
    evidence = ops.schema_evidence("b" * 40, "a" * 40)
    assert evidence["migration_in_release"] is False
OLD_READY = "cosmaneuraprodregistry.azurecr.io/cosmaneura/cosmaneura@sha256:" + "e" * 64
WRONG_READY = "cosmaneuraprodregistry.azurecr.io/cosmaneura/cosmaneura@sha256:" + "d" * 64
class FakeClock:
    """Synthetic monotonic clock; sleep advances it instead of waiting."""
    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []
    def clock(self):
        return self.now
    def sleep(self, seconds):
        assert 0 < seconds <= ops.READY_POLL_INTERVAL_S
        self.sleeps.append(seconds)
        self.now += seconds
class FakeAzure:
    """Synthetic az: image_for(name, show_call_number) -> image on that app's ready revision."""
    def __init__(self, image_for, clock, read_cost=0.5):
        self.image_for, self.clock, self.read_cost = image_for, clock, read_cost
        self.shows: dict[str, int] = {n: 0 for n in ops.APPS}
        self.calls: list[tuple[str, str]] = []
    def __call__(self, args, timeout=None):
        assert timeout is not None and 0 < timeout <= ops.READY_POLL_DEADLINE_S
        self.clock.now += self.read_cost
        name = args[args.index("-n") + 1]
        if args[:2] == ["containerapp", "show"]:
            self.shows[name] += 1
            self.calls.append(("show", name))
            return {"properties": {"latestReadyRevisionName": f"{name}--rev{self.shows[name]}"}}
        assert args[:3] == ["containerapp", "revision", "show"]
        self.calls.append(("revision", name))
        image = self.image_for(name, self.shows[name])
        if isinstance(image, Exception):
            raise image
        return {"properties": {"template": {"containers": [{"image": image}]}}}
def run_verify(tmp_path, monkeypatch, image_for):
    baseline = tmp_path / "baseline.json"
    evidence = tmp_path / "evidence.json"
    baseline.write_text(json.dumps(baseline_payload()) + "\n")
    rolled = []
    monkeypatch.setattr(ops, "rollback", lambda path: rolled.append(path))
    ok = mock.MagicMock(
        __enter__=lambda s: s, __exit__=lambda *a: False, status=200,
        getcode=lambda: 200, read=lambda n=256: b"ok",
    )
    monkeypatch.setattr(ops.urllib.request, "urlopen", lambda *a, **k: ok)
    fake_clock = FakeClock()
    az = FakeAzure(image_for, fake_clock)
    monkeypatch.setattr(ops, "az_json", az)
    raised = None
    try:
        ops.verify_ready(
            EXPECTED, baseline, evidence, sleep=fake_clock.sleep, clock=fake_clock.clock)
    except SystemExit as exc:
        raised = exc
    return raised, rolled, json.loads(evidence.read_text()), fake_clock, az, baseline
def test_verify_ready_immediate_match_passes_without_sleeping(tmp_path, monkeypatch):
    raised, rolled, ev, clock, _az, _ = run_verify(tmp_path, monkeypatch, lambda n, i: EXPECTED)
    assert raised is None and rolled == []
    assert ev["result"] == "passed" and clock.sleeps == []
    assert {n: ev["apps"][n]["image"] for n in ops.APPS} == {n: EXPECTED for n in ops.APPS}
    assert ev["ready_poll"]["rounds"] == 1
def test_verify_ready_delayed_convergence_passes(tmp_path, monkeypatch):
    # Old ready revision on the first reads (the 47597075079 race), then the expected digest.
    converge_at = {ops.APPS[0]: 3, ops.APPS[1]: 2, ops.APPS[2]: 4}
    def image_for(name, show):
        return EXPECTED if show >= converge_at[name] else OLD_READY
    raised, rolled, ev, clock, az, _ = run_verify(tmp_path, monkeypatch, image_for)
    assert raised is None and rolled == []
    assert ev["result"] == "passed"
    assert all(ev["apps"][n]["image"] == EXPECTED for n in ops.APPS)
    assert az.shows == converge_at  # a converged app is not re-read
    assert ev["ready_poll"]["rounds"] == 4
    assert clock.sleeps == [ops.READY_POLL_INTERVAL_S] * 3
    assert ev["ready_poll"]["elapsed_s"] < ops.READY_POLL_DEADLINE_S
def test_verify_ready_read_error_on_one_app_rolls_back_without_retry(tmp_path, monkeypatch):
    bad = ops.APPS[1]
    def image_for(name, show):
        if name == bad:
            return subprocess.CalledProcessError(1, ["az"])
        return OLD_READY if show == 1 else EXPECTED
    raised, rolled, ev, clock, az, baseline = run_verify(tmp_path, monkeypatch, image_for)
    assert raised is not None and raised.code == 1
    assert rolled == [baseline]
    assert ev["error"]["type"] == "CalledProcessError" and "result" not in ev
    assert az.shows[bad] == 1 and clock.sleeps == []  # a failed read is never retried
def test_verify_ready_missing_ready_revision_rolls_back_immediately(tmp_path, monkeypatch):
    tmp2 = tmp_path
    gone = ops.APPS[2]
    def no_ready(args, timeout=None):
        name = args[args.index("-n") + 1]
        if args[:2] == ["containerapp", "show"]:
            return {"properties": {"latestReadyRevisionName": None if name == gone else f"{name}--r"}}
        return {"properties": {"template": {"containers": [{"image": OLD_READY}]}}}
    baseline = tmp2 / "baseline.json"
    evidence = tmp2 / "evidence.json"
    baseline.write_text(json.dumps(baseline_payload()) + "\n")
    rolled2 = []
    monkeypatch.setattr(ops, "rollback", lambda path: rolled2.append(path))
    monkeypatch.setattr(ops, "az_json", no_ready)
    fake_clock = FakeClock()
    with pytest.raises(SystemExit):
        ops.verify_ready(EXPECTED, baseline, evidence, sleep=fake_clock.sleep, clock=fake_clock.clock)
    assert rolled2 == [baseline] and fake_clock.sleeps == []
    assert json.loads(evidence.read_text())["apps"][gone] == {"error": "missing_ready_revision"}
def test_verify_ready_timeout_on_later_app_rolls_back(tmp_path, monkeypatch, capsys):
    last = ops.APPS[2]
    def image_for(name, show):
        if name == last:
            return OLD_READY
        return EXPECTED if show >= 2 else OLD_READY
    raised, rolled, ev, clock, az, baseline = run_verify(tmp_path, monkeypatch, image_for)
    assert raised is not None and raised.code == 1
    assert rolled == [baseline]
    assert "result" not in ev
    assert ev["ready_poll"]["timed_out"] == [last]
    assert ev["apps"][ops.APPS[0]]["image"] == EXPECTED and ev["apps"][ops.APPS[1]]["image"] == EXPECTED
    assert ev["apps"][last]["image"] == OLD_READY
    # hard deadline: no read or sleep runs past 120s from the start of polling
    assert clock.now - 1000.0 <= ops.READY_POLL_DEADLINE_S + az.read_cost
    assert sum(clock.sleeps) < ops.READY_POLL_DEADLINE_S
    assert az.shows[last] >= 20
    assert f"{last} ready revision digest mismatch after 120s" in capsys.readouterr().err
def test_verify_ready_wrong_digest_never_passes(tmp_path, monkeypatch):
    raised, rolled, ev, _clock, _az, baseline = run_verify(
        tmp_path, monkeypatch, lambda n, i: WRONG_READY)
    assert raised is not None and rolled == [baseline]
    assert "result" not in ev
    assert sorted(ev["ready_poll"]["timed_out"]) == sorted(ops.APPS)
    assert all(ev["apps"][n]["image"] == WRONG_READY for n in ops.APPS)
def test_verify_ready_hung_read_is_bounded_by_deadline(tmp_path, monkeypatch):
    # A read that would outlive the deadline gets a subprocess timeout <= remaining time.
    seen = []
    def hung(args, timeout=None):
        seen.append(timeout)
        raise subprocess.TimeoutExpired(["az"], timeout or 0.0)
    baseline = tmp_path / "baseline.json"
    evidence = tmp_path / "evidence.json"
    baseline.write_text(json.dumps(baseline_payload()) + "\n")
    rolled = []
    monkeypatch.setattr(ops, "rollback", lambda path: rolled.append(path))
    monkeypatch.setattr(ops, "az_json", hung)
    ok = mock.MagicMock(
        __enter__=lambda s: s, __exit__=lambda *a: False, status=200,
        getcode=lambda: 200, read=lambda n=256: b"ok",
    )
    monkeypatch.setattr(ops.urllib.request, "urlopen", lambda *a, **k: ok)
    fake_clock = FakeClock()
    with pytest.raises(SystemExit):
        ops.verify_ready(EXPECTED, baseline, evidence, sleep=fake_clock.sleep, clock=fake_clock.clock)
    assert rolled == [baseline] and seen == [ops.READY_POLL_DEADLINE_S]
def test_az_json_passes_timeout_to_subprocess(monkeypatch):
    seen = {}
    def fake_check_output(args, text, timeout):
        seen["timeout"] = timeout
        return "{}"
    monkeypatch.setattr(ops.subprocess, "check_output", fake_check_output)
    assert ops.az_json(["containerapp", "show"], timeout=7.5) == {}
    assert seen == {"timeout": 7.5}
