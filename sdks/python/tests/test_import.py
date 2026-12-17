"""Top-level facade, versioning, and lazy-import isolation tests for ``atif``."""

import subprocess
import sys
import warnings
from importlib import metadata
from typing import get_args

import pytest

import atif
import atif.v1
import atif.v1.utils

_PYPI_1_8_0_AMBIGUOUS = (
    "ContentPart",
    "ContentPartType",
    "FinalMetrics",
    "ReasoningEffort",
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


_EXPECTED_LAZY_EXPORTS = {
    "ActionNormalizer",
    "ActionNormalizerChain",
    "AmbiguousAdapterError",
    "AtifDecodeError",
    "AtifError",
    "BlobStore",
    "BuiltinActionNormalizer",
    "DetectedFormat",
    "EventWriter",
    "Finding",
    "LimitExceededError",
    "MigrationError",
    "MissingExtraError",
    "NoopActionNormalizer",
    "ReadLimits",
    "Rule",
    "Severity",
    "StreamConsolidator",
    "TreeIndex",
    "UnsupportedFormatError",
    "UnsupportedVersionError",
    "ValidationContext",
    "Validator",
    "consolidate",
    "default_rules",
    "detect_format",
    "downgrade_to_v1",
    "dump",
    "dump_record",
    "dumps",
    "fold_tool_name",
    "hydrate",
    "hydrate_trajectory",
    "iter_raw_records",
    "iter_records",
    "load",
    "load_trajectories",
    "loads",
    "normalize_action",
    "normalize_document_actions",
    "normalize_trajectory_actions",
    "parse_record",
    "upgrade_v1",
    "validate",
    "validate_bytes",
    "validate_document",
    "write_raw_records",
    "write_records",
}


def test_top_level_exports_and_dir_exclude_models() -> None:
    """Model classes live under ``atif.v1`` / ``atif.v2``, never eagerly on ``atif``."""
    assert set(atif.__all__) == {"SCHEMA_VERSION", "__version__"} | _EXPECTED_LAZY_EXPORTS

    visible = set(dir(atif))
    assert {
        "SCHEMA_VERSION",
        "__version__",
        "__all__",
        "__doc__",
        "__file__",
        "__path__",
        "adapters",
        "v1",
        "v2",
        *_EXPECTED_LAZY_EXPORTS,
    } <= visible
    for internal in (
        "_AMBIGUOUS",
        "_V1_ONLY",
        "_LAZY",
        "_LAZY_SUBPACKAGES",
        "_INTERNAL_SUBMODULES",
        "_json_utils",
        "_optional",
        "Any",
        "TYPE_CHECKING",
        "import_module",
        "warnings",
        "blobs",
        "codec",
        "consolidation",
        "errors",
        "findings",
        "hydration",
        "migration",
        "normalization",
        "validation",
    ):
        assert internal not in visible

    for name in (*_PYPI_1_8_0_AMBIGUOUS, *_PYPI_1_8_0_V1_ONLY):
        assert name not in atif.__dict__
        assert name not in visible


def test_lazy_subpackages_and_exports_resolve_in_fresh_subprocess() -> None:
    """``atif.v1``, ``atif.v2``, and every ``_LAZY`` symbol resolve lazily and cache cleanly."""
    names = sorted(_EXPECTED_LAZY_EXPORTS)
    proc = _run_python(
        "import atif\n"
        "assert atif.v1.__name__ == 'atif.v1'\n"
        "assert atif.v2.__name__ == 'atif.v2'\n"
        f"for n in {names!r}:\n"
        "    assert getattr(atif, n) is not None and n in atif.__dict__\n"
        "visible = set(dir(atif))\n"
        "assert {'adapters', 'v1', 'v2'} <= visible\n"
        "assert {'blobs', 'codec', 'consolidation', 'errors', 'findings', 'hydration', "
        "'migration', 'normalization', 'validation'}.isdisjoint(visible), visible\n"
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("name", _PYPI_1_8_0_AMBIGUOUS)
def test_ambiguous_names_exist_on_both_v1_and_v2(name: str) -> None:
    """Every ``ImportError`` pointer emitted by ``atif.__getattr__`` resolves on v1 and v2."""
    import atif.v2

    assert hasattr(atif.v1, name)
    assert hasattr(atif.v2, name)


def test_all_17_pypi_1_8_0_exports_are_classified() -> None:
    """Ensure every export from PyPI ``atif==1.8.0`` is accounted for in immutable sets."""
    assert isinstance(atif._AMBIGUOUS, frozenset)
    assert isinstance(atif._V1_ONLY, frozenset)
    assert len(_PYPI_1_8_0_AMBIGUOUS) + len(_PYPI_1_8_0_V1_ONLY) == 17
    assert set(_PYPI_1_8_0_AMBIGUOUS).isdisjoint(_PYPI_1_8_0_V1_ONLY)
    assert set(_PYPI_1_8_0_AMBIGUOUS) == atif._AMBIGUOUS
    assert set(_PYPI_1_8_0_V1_ONLY) == atif._V1_ONLY


def test_lazy_import_isolation_in_fresh_subprocesses() -> None:
    """``import atif`` and ``import atif.v1*`` only load allowlisted modules and never warn."""
    proc_root = _run_python(
        "import sys, atif; "
        "loaded = {m for m in sys.modules if m == 'atif' or m.startswith('atif.')}; "
        "assert loaded == {'atif', 'atif._version'}, loaded"
    )
    assert proc_root.returncode == 0, proc_root.stderr

    for target in ("atif.v1", "atif.v1.utils", "atif.v1.validator"):
        proc = _run_python(
            f"import sys, {target}; "
            "loaded = {m for m in sys.modules if m == 'atif' or m.startswith('atif.')}; "
            "allowed = {'atif', 'atif._version', 'atif._optional', 'atif.errors'} "
            "| {m for m in loaded if m == 'atif.v1' or m.startswith('atif.v1.')}; "
            f"assert {target!r} in loaded, loaded; "
            "assert loaded <= allowed, loaded"
        )
        assert proc.returncode == 0, proc.stderr

    proc_hydrate = _run_python(
        "import sys; from atif import TreeIndex, hydrate, hydrate_trajectory; "
        "assert 'atif.hydration' in sys.modules; "
        "assert not any(m == 'atif.v1' or m.startswith('atif.v1.') for m in sys.modules), "
        "[m for m in sys.modules if m.startswith('atif')]"
    )
    assert proc_hydrate.returncode == 0, proc_hydrate.stderr

    proc_consolidate = _run_python(
        "import sys; from atif import StreamConsolidator, consolidate; "
        "assert 'atif.consolidation' in sys.modules; "
        "assert not any(m == 'atif.v1' or m.startswith('atif.v1.') for m in sys.modules), "
        "[m for m in sys.modules if m.startswith('atif')]"
    )
    assert proc_consolidate.returncode == 0, proc_consolidate.stderr

    proc_norm_and_load_traj = _run_python(
        "import io, sys\n"
        "from atif import ActionNormalizer, normalize_action, load_trajectories, "
        "upgrade_v1, downgrade_to_v1\n"
        "v2_traj = (\n"
        '    b\'{"type":"meta","meta":{"schema_version":"ATIF-v2.0",'
        '"document_type":"trajectories"}}\\n\'\n'
        '    b\'{"type":"trajectory","trajectory_id":"t1",'
        '"trajectory":{"agent":{"name":"a"}}}\\n\'\n'
        ")\n"
        "doc = load_trajectories(io.BytesIO(v2_traj))\n"
        "assert doc.trajectories[0].trajectory_id == 't1'\n"
        "v2_ev = (\n"
        '    b\'{"type":"meta","meta":{"schema_version":"ATIF-v2.0",'
        '"document_type":"events"}}\\n\'\n'
        '    b\'{"type":"event","trajectory_id":"t2","event":{"event_id":"e1",'
        '"timestamp":"2026-10-30T12:00:00Z","trajectory":{"agent":{"name":"a"}}}}\\n\'\n'
        ")\n"
        "ev_doc = load_trajectories(io.BytesIO(v2_ev))\n"
        "assert ev_doc.trajectories[0].trajectory_id == 't2'\n"
        "assert not any(m == 'atif.v1' or m.startswith('atif.v1.') for m in sys.modules), "
        "[m for m in sys.modules if m.startswith('atif')]\n"
    )
    assert proc_norm_and_load_traj.returncode == 0, proc_norm_and_load_traj.stderr


@pytest.mark.parametrize("name", _PYPI_1_8_0_V1_ONLY)
def test_v1_only_top_level_names_warn_and_resolve(name: str) -> None:
    """V1-only names emit ``DeprecationWarning`` pointing to the caller and stay uncached."""
    expected = getattr(atif.v1, name)
    with pytest.warns(DeprecationWarning, match=rf"atif\.v1\.{name}") as record:
        resolved = getattr(atif, name)
    assert resolved is expected
    assert len(record) == 1
    assert record[0].filename == __file__
    # Keep uncached so subsequent accesses continue to emit DeprecationWarning.
    assert name not in atif.__dict__


def test_from_import_v1_only_warning_semantics() -> None:
    """Pin ``from atif import Agent`` warning counts under ``always`` and ``default`` filters."""
    with warnings.catch_warnings(record=True) as always_records:
        warnings.simplefilter("always")
        from atif import Agent  # ty: ignore[missing-module-member]

    assert Agent is atif.v1.Agent
    # Because `_V1_ONLY` stays uncached in `atif.__dict__`, CPython invokes
    # `__getattr__` in both `_handle_fromlist` (`hasattr`) and `IMPORT_FROM`.
    assert len(always_records) == 2
    assert all(issubclass(r.category, DeprecationWarning) for r in always_records)
    assert all(r.filename == __file__ for r in always_records)

    with warnings.catch_warnings(record=True) as default_records:
        warnings.simplefilter("default")
        namespace: dict[str, object] = {"__name__": "_atif_test_dedup"}
        exec("from atif import Agent", namespace)

    assert namespace["Agent"] is atif.v1.Agent
    assert len(default_records) == 1
    assert issubclass(default_records[0].category, DeprecationWarning)


@pytest.mark.parametrize("name", _PYPI_1_8_0_AMBIGUOUS)
def test_ambiguous_top_level_names_raise_import_error(name: str) -> None:
    """Ambiguous v1/v2 names raise ``ImportError`` via both ``getattr`` and ``from`` import."""
    for trigger in (
        lambda: getattr(atif, name),
        lambda: exec(f"from atif import {name}", {}),
    ):
        with pytest.raises(ImportError) as exc_info:
            trigger()
        message = str(exc_info.value)
        assert f"atif.{name}" in message
        assert f"atif.v1.{name}" in message
        assert f"atif.v2.{name}" in message


def test_hasattr_and_getattr_default_propagate_ambiguous_import_error() -> None:
    """Pin CPython behavior: ``ImportError`` from ``__getattr__`` is not swallowed."""
    with pytest.raises(ImportError, match=r"atif\.v1\.Trajectory.*atif\.v2\.Trajectory"):
        hasattr(atif, "Trajectory")
    with pytest.raises(ImportError, match=r"atif\.v1\.Trajectory.*atif\.v2\.Trajectory"):
        getattr(atif, "Trajectory", None)


def test_unknown_top_level_attribute_raises_attribute_error() -> None:
    """Unknown attribute access raises standard ``AttributeError``."""
    missing_attr = "DoesNotExist"
    with pytest.raises(AttributeError, match="module 'atif' has no attribute 'DoesNotExist'"):
        getattr(atif, missing_attr)


def test_v1_compatibility_type_aliases_match_model_fields() -> None:
    """Guard against drift between ``atif.v1`` compatibility aliases and model field types."""
    assert get_args(atif.v1.ImageMediaType) == get_args(
        atif.v1.ImageSource.model_fields["media_type"].annotation
    )
    assert get_args(atif.v1.AudioMediaType) == get_args(
        atif.v1.AudioSource.model_fields["media_type"].annotation
    )
    assert get_args(atif.v1.ContentPartType) == get_args(
        atif.v1.ContentPart.model_fields["type"].annotation
    )
    assert get_args(atif.v1.StepSource) == get_args(atif.v1.Step.model_fields["source"].annotation)
    assert set(get_args(atif.v1.ReasoningEffort)) | {type(None)} == set(
        get_args(atif.v1.Step.model_fields["reasoning_effort"].annotation)
    )


def test_model_usage_identity_annotations_and_config() -> None:
    """``atif.v1.ModelUsage`` matches Harbor's class identity, annotations, defaults, and config."""
    assert atif.v1.ModelUsage is atif.v1.utils.ModelUsage
    assert atif.v1.ModelUsage.model_config == {}
    assert {name: field.annotation for name, field in atif.v1.ModelUsage.model_fields.items()} == {
        "n_input_tokens": int,
        "n_cache_tokens": int,
        "n_output_tokens": int,
        "cost_usd": float | None,
    }
    usage = atif.v1.ModelUsage()
    assert usage.n_input_tokens == 0
    assert usage.n_cache_tokens == 0
    assert usage.n_output_tokens == 0
    assert usage.cost_usd is None
