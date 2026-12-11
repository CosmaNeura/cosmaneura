import httpx
from structlog.testing import capture_logs

import app.services.rxnorm as rxnorm
from app.services.rxnorm import normalize_drug_name


def test_unshareable_name_makes_no_http_call(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("RxNav must not be called for unshareable names")

    monkeypatch.setattr(rxnorm, "should_use_test_fallback", lambda: False)
    monkeypatch.setattr(httpx, "get", boom)
    assert normalize_drug_name("Synthetic Person born 1900-01-01") == (None, None)


def test_lookup_failure_log_has_no_error_text(monkeypatch):
    def boom(*_a, **_k):
        raise httpx.ConnectError(
            "https://rxnav.nlm.nih.gov/REST/rxcui.json?name=secretpatient"
        )

    monkeypatch.setattr(rxnorm, "should_use_test_fallback", lambda: False)
    monkeypatch.setattr(httpx, "get", boom)

    with capture_logs() as logs:
        assert normalize_drug_name("metformin") == (None, None)

    failures = [entry for entry in logs if entry.get("event") == "rxnorm lookup failed"]
    assert failures
    for entry in failures:
        assert entry.get("error_type") == "ConnectError"
        assert "error" not in entry
        assert "secretpatient" not in str(entry)
