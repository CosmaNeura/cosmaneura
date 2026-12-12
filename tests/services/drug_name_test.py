import pytest

from app.services.drug_name import shareable_drug_name


@pytest.mark.parametrize(
    "name",
    [
        "metformin",
        "fish oil",
        "vitamin d",
        "Tylenol",
        "lisinopril",
        "ibuprofen",
        "co-q10",
        "a.b",
        "drug+/-extra",
        "one two three four",
    ],
)
def test_shareable_drug_name_accepts(name):
    result = shareable_drug_name(name)
    assert result is not None
    assert result == " ".join(name.split())


@pytest.mark.parametrize(
    "name",
    [
        None,
        "",
        "   ",
        "a" * 61,
        "one two three four five",
        "metformin 500mg",
        "Synthetic Person born 1900-01-01",
        "5-HTP",
        "5htp",
        "Tylenol (acetaminophen)",
        "drug,name",
        "123abc",
        "mrn 12345",
        "phone 5551234567",
        "name@example.com",
        "one\ttwo\tthree\tfour\tfive",
        "has 999 digits",
        "d1 d2 d3 d4",
    ],
)
def test_shareable_drug_name_rejects(name):
    assert shareable_drug_name(name) is None


def test_shareable_drug_name_collapses_whitespace():
    assert shareable_drug_name("  metformin   tartrate  ") == "metformin tartrate"
