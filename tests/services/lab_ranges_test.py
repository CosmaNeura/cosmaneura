from app.services.lab_ranges import (
    DEFAULT_RANGES,
    NO_RANGE,
    OPTIMAL,
    OUTSIDE_STANDARD,
    OUTSIDE_STANDARD_WITHIN_OPTIMAL,
    UNIT_MISMATCH,
    WITHIN_STANDARD,
    RangeSpec,
    classify,
    default_range,
    evaluate,
    normalize_unit,
)


def test_classify_optimal():
    spec = RangeSpec("ng/mL", 30, 100, 40, 60)
    assert classify(50, spec, result_unit=spec.unit) == OPTIMAL


def test_classify_within_standard_but_outside_optimal():
    spec = RangeSpec("ng/mL", 30, 100, 40, 60)
    assert (
        classify(35, spec, result_unit=spec.unit) == WITHIN_STANDARD
    )  # passes standard, below optimal
    assert (
        classify(80, spec, result_unit=spec.unit) == WITHIN_STANDARD
    )  # passes standard, above optimal


def test_classify_outside_standard():
    spec = RangeSpec("ng/mL", 30, 100, 40, 60)
    assert classify(20, spec, result_unit=spec.unit) == OUTSIDE_STANDARD
    assert classify(120, spec, result_unit=spec.unit) == OUTSIDE_STANDARD


def test_lower_is_better_unbounded_low():
    # hs-CRP: standard <3.0, optimal <1.0
    spec = RangeSpec("mg/L", None, 3.0, None, 1.0)
    assert classify(0.5, spec, result_unit=spec.unit) == OPTIMAL
    assert classify(2.0, spec, result_unit=spec.unit) == WITHIN_STANDARD
    assert classify(5.0, spec, result_unit=spec.unit) == OUTSIDE_STANDARD


def test_higher_is_better_unbounded_high():
    # HDL: standard >40, optimal >60
    spec = RangeSpec("mg/dL", 40, None, 60, None)
    assert classify(70, spec, result_unit=spec.unit) == OPTIMAL
    assert classify(50, spec, result_unit=spec.unit) == WITHIN_STANDARD
    assert classify(30, spec, result_unit=spec.unit) == OUTSIDE_STANDARD


def test_boundaries_are_inclusive_of_the_range():
    spec = RangeSpec("ng/mL", 30, 100, 40, 60)
    assert classify(40, spec, result_unit=spec.unit) == OPTIMAL  # exactly optimal_low
    assert classify(60, spec, result_unit=spec.unit) == OPTIMAL  # exactly optimal_high
    assert (
        classify(30, spec, result_unit=spec.unit) == WITHIN_STANDARD
    )  # exactly standard_low


def test_no_spec_is_no_range():
    assert classify(5, None) == NO_RANGE


def test_default_range_lookup():
    assert default_range("tsh") is not None
    assert default_range("not_a_marker") is None


def test_every_default_range_is_coherent():
    assert DEFAULT_RANGES, (
        "there is nothing to check, so the assertions below would pass vacuously"
    )
    for spec in DEFAULT_RANGES.values():
        if spec.standard_low is not None and spec.standard_high is not None:
            assert spec.standard_low < spec.standard_high
        if spec.optimal_low is not None and spec.optimal_high is not None:
            assert spec.optimal_low < spec.optimal_high


def test_classify_outside_standard_but_within_optimal():
    """Both facts are reported rather than one winning.

    A functional optimal window may legitimately extend past the standard
    ceiling — magnesium is the platform default that does. Collapsing this to
    "outside standard" reads as plainly abnormal and hides that the value is
    exactly where the provider's own target wants it; collapsing it to "optimal"
    hides that it clears the standard interval.
    """

    spec = RangeSpec("mg/dL", 1.7, 2.2, 2.0, 2.4)
    assert classify(2.3, spec, result_unit=spec.unit) == OUTSIDE_STANDARD_WITHIN_OPTIMAL
    # inside both windows is still plain optimal
    assert classify(2.1, spec, result_unit=spec.unit) == OPTIMAL
    # outside both is still plain outside-standard
    assert classify(2.5, spec, result_unit=spec.unit) == OUTSIDE_STANDARD
    assert classify(1.5, spec, result_unit=spec.unit) == OUTSIDE_STANDARD
    # below standard but above optimal_low cannot happen here; check the low side
    assert classify(1.8, spec, result_unit=spec.unit) == WITHIN_STANDARD


def test_nested_ranges_are_unaffected_by_the_dual_label():
    "the 14 biomarkers whose optimal window nests inside standard behave as before"

    spec = RangeSpec("ng/mL", 30, 100, 40, 60)
    assert classify(25, spec, result_unit=spec.unit) == OUTSIDE_STANDARD
    assert classify(35, spec, result_unit=spec.unit) == WITHIN_STANDARD
    assert classify(50, spec, result_unit=spec.unit) == OPTIMAL
    assert classify(80, spec, result_unit=spec.unit) == WITHIN_STANDARD
    assert classify(120, spec, result_unit=spec.unit) == OUTSIDE_STANDARD


def test_magnesium_default_keeps_the_extended_optimal_window():
    "guards the deliberate choice — see the comment on the magnesium default"

    spec = DEFAULT_RANGES["magnesium"]
    assert spec.optimal_high is not None and spec.standard_high is not None
    assert spec.optimal_high > spec.standard_high
    assert classify(2.3, spec, result_unit=spec.unit) == OUTSIDE_STANDARD_WITHIN_OPTIMAL


def test_normalize_unit_folds_case_whitespace_and_micro():
    assert normalize_unit("  MG/dL ") == "mg/dl"
    assert normalize_unit("µmol/L") == "umol/l"
    assert normalize_unit("μmol/L") == "umol/l"
    assert normalize_unit("   ") is None
    assert normalize_unit(None) is None


def test_same_unit_classification_unchanged():
    spec = DEFAULT_RANGES["ldl_c"]  # mg/dL, optimal high 100
    assert classify(90, spec, result_unit="mg/dL", biomarker_key="ldl_c") == OPTIMAL
    assert classify(90, spec, result_unit="MG/DL", biomarker_key="ldl_c") == OPTIMAL


def test_ldl_mmol_converts_against_mg_dl_range():
    # 3.0 mmol/L × 38.67 ≈ 116 mg/dL → within standard (<130), outside optimal (<100)
    spec = DEFAULT_RANGES["ldl_c"]
    classification, bounds = evaluate(
        3.0, spec, result_unit="mmol/L", biomarker_key="ldl_c"
    )
    assert classification == WITHIN_STANDARD
    assert bounds is not None
    assert bounds.standard_high is not None and bounds.standard_high > 3.0
    assert bounds.optimal_high is not None and bounds.optimal_high < 3.0
    # 2.0 mmol/L × 38.67 ≈ 77.3 mg/dL → optimal
    assert classify(2.0, spec, result_unit="mmol/L", biomarker_key="ldl_c") == OPTIMAL
    # Without conversion this would wrongly read as optimal (<100 numeric)
    assert classify(3.0, spec, result_unit="mg/dL", biomarker_key="ldl_c") == OPTIMAL


def test_vitamin_d_nmol_converts_against_ng_ml_range():
    # 100 nmol/L / 2.496 ≈ 40.1 ng/mL → optimal (40–60)
    spec = DEFAULT_RANGES["vitamin_d_25oh"]
    assert (
        classify(100, spec, result_unit="nmol/L", biomarker_key="vitamin_d_25oh")
        == OPTIMAL
    )
    # 50 nmol/L / 2.496 ≈ 20.0 ng/mL → outside standard (<30)
    assert (
        classify(50, spec, result_unit="nmol/L", biomarker_key="vitamin_d_25oh")
        == OUTSIDE_STANDARD
    )


def test_unknown_unit_pair_is_unit_mismatch():
    spec = DEFAULT_RANGES["ldl_c"]
    assert evaluate(3.0, spec, result_unit="g/L", biomarker_key="ldl_c") == (
        UNIT_MISMATCH,
        None,
    )
    # triglycerides has no reviewed mmol/L factor (cholesterol factor must not apply)
    tg = DEFAULT_RANGES["triglycerides"]
    assert (
        classify(1.5, tg, result_unit="mmol/L", biomarker_key="triglycerides")
        == UNIT_MISMATCH
    )


def test_missing_result_unit_uses_biomarker_default():
    spec = DEFAULT_RANGES["ldl_c"]
    assert classify(90, spec, result_unit=None, biomarker_key="ldl_c") == OPTIMAL

    override = RangeSpec("mmol/L", None, 3.5, None, 2.6)
    assert classify(116, override, result_unit=" ", biomarker_key="ldl_c") == (
        WITHIN_STANDARD
    )


def test_missing_unit_on_one_side_without_default_is_unit_mismatch():
    spec = RangeSpec("mg/dL", None, 100, None, 80)
    assert classify(70, spec, biomarker_key="unknown") == UNIT_MISMATCH
    bare = RangeSpec("", None, 100, None, 80)
    assert classify(70, bare, result_unit="mg/dL") == UNIT_MISMATCH


def test_both_units_missing_keeps_prior_classification():
    bare = RangeSpec("", None, 100, None, 80)
    assert classify(70, bare, result_unit=None) == OPTIMAL
    assert classify(90, bare, result_unit=None) == WITHIN_STANDARD
