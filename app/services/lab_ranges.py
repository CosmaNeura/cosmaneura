"""
Dual-range lab interpretation: classify a biomarker value against a STANDARD
reference range and a tighter functional-medicine OPTIMAL range.

Two layers:
- Platform DEFAULTS (below): standard ranges are common medical-knowledge lab
  reference intervals; optimal ranges are conservative Cosmaneura defaults the
  provider is expected to tune to their own source (e.g. Lamkin / Fullscript).
  We do NOT copy any copyrighted range table — these are starting values, and
  the resource directory links out to the provider's chosen reference.
- Provider OVERRIDES live in the LabRangeSet table and win over the default
  for that doctor.

No PHI: biomarker keys, units, and numeric bounds only.

A bound of None means "unbounded on that side" (e.g. optimal_high=5.4 with
optimal_low=None means "lower is better, target under 5.4").
"""

from dataclasses import dataclass

from .biomarkers import default_unit


@dataclass(frozen=True)
class RangeSpec:
    unit: str
    standard_low: float | None
    standard_high: float | None
    optimal_low: float | None
    optimal_high: float | None


# key -> default range. Standard = widely published reference intervals.
# Optimal = editable functional-medicine starting targets.
DEFAULT_RANGES: dict[str, RangeSpec] = {
    "vitamin_d_25oh": RangeSpec("ng/mL", 30, 100, 40, 60),
    "vitamin_b12": RangeSpec("pg/mL", 200, 900, 500, 900),
    "folate": RangeSpec("ng/mL", 3.0, None, 10, None),
    "ferritin": RangeSpec("ng/mL", 30, 400, 50, 150),
    "tsh": RangeSpec("mIU/L", 0.4, 4.0, 0.5, 2.5),
    "free_t3": RangeSpec("pg/mL", 2.3, 4.2, 3.0, 4.2),
    "free_t4": RangeSpec("ng/dL", 0.8, 1.8, 1.0, 1.8),
    "hba1c": RangeSpec("%", None, 5.7, None, 5.4),
    # The one entry whose optimal window intentionally extends past the standard
    # one: the functional target runs to 2.4 while the standard ceiling is 2.2.
    # Kept deliberately (John, 2026-08-04) — a value in the 2.2–2.4 band is
    # reported as OUTSIDE_STANDARD_WITHIN_OPTIMAL rather than collapsed to
    # either label, since both statements are true. Revisit once there is live
    # provider feedback on how that reads in practice.
    "magnesium": RangeSpec("mg/dL", 1.7, 2.2, 2.0, 2.4),
    "potassium": RangeSpec("mmol/L", 3.5, 5.1, 4.0, 4.5),
    "crp_hs": RangeSpec("mg/L", None, 3.0, None, 1.0),
    "homocysteine": RangeSpec("µmol/L", None, 15, None, 7),
    "ldl_c": RangeSpec("mg/dL", None, 130, None, 100),
    "hdl_c": RangeSpec("mg/dL", 40, None, 60, None),
    "triglycerides": RangeSpec("mg/dL", None, 150, None, 100),
}

# classification results
OPTIMAL = "optimal"  # within the optimal window
WITHIN_STANDARD = "within_standard"  # passes standard but outside optimal
OUTSIDE_STANDARD = "outside_standard"  # outside standard, and outside optimal
# Outside the standard reference range but inside the optimal window. Reported
# as both rather than collapsed to one, because both are true: a magnesium of
# 2.3 mg/dL sits above a standard ceiling of 2.2 and inside a functional target
# of 2.0–2.4. Picking one would hide a fact the provider needs.
OUTSIDE_STANDARD_WITHIN_OPTIMAL = "outside_standard_within_optimal"
NO_RANGE = "no_range"  # we have no range for this biomarker
# Result unit and range unit disagree and no reviewed conversion applies.
# Callers that must stay API-compatible with older UIs map this to NO_RANGE.
UNIT_MISMATCH = "unit_mismatch"

# Explicit, reviewed SI ↔ conventional factors. Keyed by
# (biomarker_key, from_unit, to_unit) after normalize_unit(). Multiply the
# range bounds by the factor to express them in the result's unit. Do not invent
# factors at call time — missing entries mean UNIT_MISMATCH.
#
# Cholesterol (LDL/HDL): mmol/L → mg/dL × 38.67
#   Source: conventional clinical chemistry; MW cholesterol ≈ 386.65 g/mol,
#   so mg/dL = mmol/L × 38.67 (NCBI Bookshelf / SI lab conversion tables).
# Vitamin D 25-OH: nmol/L → ng/mL × (1/2.496)
#   Source: Endocrine Society convention — 1 ng/mL = 2.496 nmol/L.
_UNIT_CONVERSIONS: dict[tuple[str, str, str], float] = {
    ("ldl_c", "mmol/l", "mg/dl"): 38.67,
    ("ldl_c", "mg/dl", "mmol/l"): 1 / 38.67,
    ("hdl_c", "mmol/l", "mg/dl"): 38.67,
    ("hdl_c", "mg/dl", "mmol/l"): 1 / 38.67,
    ("vitamin_d_25oh", "nmol/l", "ng/ml"): 1 / 2.496,
    ("vitamin_d_25oh", "ng/ml", "nmol/l"): 2.496,
}


def normalize_unit(unit: str | None) -> str | None:
    "case/whitespace/micro-sign fold; empty after strip → None"
    if unit is None:
        return None
    folded = unit.strip().lower().replace("µ", "u").replace("μ", "u")
    folded = "".join(folded.split())
    return folded or None


def _scale_bound(bound: float | None, factor: float) -> float | None:
    return bound * factor if bound is not None else None


def _below(value: float, low: float | None) -> bool:
    return low is not None and value < low


def _above(value: float, high: float | None) -> bool:
    return high is not None and value > high


def classify(
    value: float,
    spec: RangeSpec | None,
    *,
    result_unit: str | None = None,
    biomarker_key: str | None = None,
) -> str:
    classification, _ = evaluate(
        value, spec, result_unit=result_unit, biomarker_key=biomarker_key
    )
    return classification


def evaluate(
    value: float,
    spec: RangeSpec | None,
    *,
    result_unit: str | None = None,
    biomarker_key: str | None = None,
) -> tuple[str, RangeSpec | None]:
    """Return the classification and the bounds in the result's unit."""
    if spec is None:
        return NO_RANGE, None

    result_u = normalize_unit(result_unit)
    range_u = normalize_unit(spec.unit)
    if result_u is None and range_u is not None and biomarker_key:
        result_u = normalize_unit(default_unit(biomarker_key))

    if result_u != range_u:
        if result_u is None or range_u is None or not biomarker_key:
            return UNIT_MISMATCH, None
        factor = _UNIT_CONVERSIONS.get((biomarker_key, range_u, result_u))
        if factor is None:
            return UNIT_MISMATCH, None
        spec = RangeSpec(
            unit=result_u,
            standard_low=_scale_bound(spec.standard_low, factor),
            standard_high=_scale_bound(spec.standard_high, factor),
            optimal_low=_scale_bound(spec.optimal_low, factor),
            optimal_high=_scale_bound(spec.optimal_high, factor),
        )

    outside_standard = _below(value, spec.standard_low) or _above(
        value, spec.standard_high
    )
    outside_optimal = _below(value, spec.optimal_low) or _above(
        value, spec.optimal_high
    )

    # Standard and optimal are independent windows, and an optimal window may
    # legitimately extend past the standard one (functional targets often do).
    # Report the combination rather than letting the standard check win, so a
    # value that is above a standard ceiling but inside the optimal target says
    # exactly that instead of reading as plainly abnormal.
    if outside_standard:
        return (
            OUTSIDE_STANDARD if outside_optimal else OUTSIDE_STANDARD_WITHIN_OPTIMAL,
            spec,
        )

    return (WITHIN_STANDARD if outside_optimal else OPTIMAL), spec


def default_range(biomarker_key: str) -> RangeSpec | None:
    return DEFAULT_RANGES.get(biomarker_key)
