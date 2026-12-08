"""T2 path for Stage B preflight unit tests.

The executable suite lives in
``ops/production-checks/test_stage_b_preflight.py`` so CI's top-level
``unittest discover`` loads it without also importing the pinned runner
synthetic suite in this directory.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_SUITE = Path(__file__).resolve().parents[1] / "test_stage_b_preflight.py"
_SPEC = importlib.util.spec_from_file_location(
    "stage_b_preflight_ci_suite",
    _SUITE,
)
if _SPEC is None or _SPEC.loader is None:  # pragma: no cover
    raise RuntimeError("Stage B preflight CI suite could not be loaded")
_MODULE = importlib.util.module_from_spec(_SPEC)
sys.modules["stage_b_preflight_ci_suite"] = _MODULE
_SPEC.loader.exec_module(_MODULE)

# Re-export TestCase classes for direct discovery from this path.
StageBDetectionTests = _MODULE.StageBDetectionTests
DrainTimeTests = _MODULE.DrainTimeTests
EvaluateGateTests = _MODULE.EvaluateGateTests
ConfigParseTests = _MODULE.ConfigParseTests
