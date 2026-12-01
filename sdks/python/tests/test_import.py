"""Top-level facade, versioning, and lazy-import isolation tests for ``atif``."""

import subprocess
import sys
from importlib import metadata

import pytest

import atif
import atif.v1
import atif.v1.utils

_PYPI_1_8_0_AMBIGUOUS = (
    "ContentPart",
    "ContentPartType",
    "FinalMetrics",
    "Step",
    "StepSource",
    "Trajectory",
)

_PYPI_1_8_0_V1_ONLY = (
    "Agent",
    "AudioMediaType",
    "AudioSource",
    "ImageMediaType",
    "ImageSource",
    "Metrics",
    "Observation",
    "ObservationResult",
    "ReasoningEffort",
    "SubagentTrajectoryRef",
    "ToolCall",
)


def _run_python(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-W", "error::DeprecationWarning", "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )


def test_version_matches_package_metadata() -> None:
    """Verify ``__version__`` matches ``pyproject.toml`` metadata and ``SCHEMA_VERSION``."""
    assert isinstance(atif.__version__, str)
    assert atif.__version__ == metadata.version("atif")
    assert atif.SCHEMA_VERSION == "ATIF-v2.0"


def test_top_level_exports_exclude_models() -> None:
    """Model classes live under ``atif.v1`` / ``atif.v2``, never eagerly on ``atif``."""
    assert set(atif.__all__) == {"SCHEMA_VERSION", "__version__"}
    assert dir(atif) == ["SCHEMA_VERSION", "__version__"]
    for name in (*_PYPI_1_8_0_AMBIGUOUS, *_PYPI_1_8_0_V1_ONLY):
        assert name not in atif.__dict__


def test_all_17_pypi_1_8_0_exports_are_classified() -> None:
    """Ensure every export from PyPI ``atif==1.8.0`` is accounted for without overlap."""
    assert len(_PYPI_1_8_0_AMBIGUOUS) + len(_PYPI_1_8_0_V1_ONLY) == 17
    assert set(_PYPI_1_8_0_AMBIGUOUS).isdisjoint(_PYPI_1_8_0_V1_ONLY)
    assert set(_PYPI_1_8_0_AMBIGUOUS) == atif._AMBIGUOUS
    assert set(_PYPI_1_8_0_V1_ONLY) == atif._V1_ONLY


def test_lazy_import_isolation_in_fresh_subprocesses() -> None:
    """``import atif`` and ``import atif.v1`` stay lazy and emit no DeprecationWarning."""
    proc_root = _run_python(
        "import sys, atif; assert 'atif.v1' not in sys.modules; assert 'atif.v2' not in sys.modules"
    )
    assert proc_root.returncode == 0, proc_root.stderr

    proc_v1 = _run_python(
        "import sys, atif.v1; assert 'atif.v1' in sys.modules; assert 'atif.v2' not in sys.modules"
    )
    assert proc_v1.returncode == 0, proc_v1.stderr

    proc_utils = _run_python(
        "import sys, atif.v1.utils; "
        "assert 'atif.v2' not in sys.modules; "
        "assert hasattr(atif.v1.utils, 'ModelUsage')"
    )
    assert proc_utils.returncode == 0, proc_utils.stderr


@pytest.mark.parametrize("name", _PYPI_1_8_0_V1_ONLY)
def test_v1_only_top_level_names_warn_and_resolve(name: str) -> None:
    """V1-only names emit ``DeprecationWarning`` and return ``atif.v1.<name>``."""
    expected = getattr(atif.v1, name)
    with pytest.warns(DeprecationWarning, match=rf"atif\.v1\.{name}"):
        resolved = getattr(atif, name)
    assert resolved is expected
    # Keep uncached so subsequent accesses continue to emit DeprecationWarning.
    assert name not in atif.__dict__


@pytest.mark.parametrize("name", _PYPI_1_8_0_AMBIGUOUS)
def test_ambiguous_top_level_names_raise_import_error(name: str) -> None:
    """Ambiguous v1/v2 names fail loudly with an ``ImportError`` naming both packages."""
    with pytest.raises(ImportError) as exc_info:
        getattr(atif, name)
    message = str(exc_info.value)
    assert f"atif.{name}" in message
    assert "atif.v1." in message
    assert "atif.v2." in message


def test_unknown_top_level_attribute_raises_attribute_error() -> None:
    """Unknown attribute access raises standard ``AttributeError``."""
    missing_attr = "DoesNotExist"
    with pytest.raises(AttributeError, match="module 'atif' has no attribute 'DoesNotExist'"):
        getattr(atif, missing_attr)


def test_model_usage_identity_and_fields() -> None:
    """``atif.v1.ModelUsage`` and ``atif.v1.utils.ModelUsage`` are the exact same class."""
    assert atif.v1.ModelUsage is atif.v1.utils.ModelUsage
    usage = atif.v1.ModelUsage()
    assert list(atif.v1.ModelUsage.model_fields) == [
        "n_input_tokens",
        "n_cache_tokens",
        "n_output_tokens",
        "cost_usd",
    ]
    assert usage.n_input_tokens == 0
    assert usage.n_cache_tokens == 0
    assert usage.n_output_tokens == 0
    assert usage.cost_usd is None
