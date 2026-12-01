"""Contracts shared by language scanners and project relation derivation."""

from dataclasses import FrozenInstanceError

import pytest

from codesense.lang import RelationContext, ScanResult


def test_old_scan_and_relation_construction_still_work() -> None:
    result = ScanResult(())
    assert result.references == ()
    assert result.scopes == ()
    assert result.bindings == ()
    assert result.uses == ()
    assert result.diagnostics.items == ()
    assert result.diagnostics.recovered_declarations == 0
    assert result.diagnostics.skipped_declarations == 0
    assert RelationContext(()).files == ()


def test_fact_records_are_frozen() -> None:
    from codesense.lang import BindingFact, SourceSpan

    span = SourceSpan(1, 0, 1, 3)
    binding = BindingFact("module", "run", "declaration", "", span)
    with pytest.raises(FrozenInstanceError):
        span.line = 2  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        binding.name = "stop"  # type: ignore[misc]


def test_definition_position_disambiguates_same_name() -> None:
    from codesense.lang import DeclarationKey

    assert DeclarationKey("run", 1, 0) != DeclarationKey("run", 2, 0)
    assert DeclarationKey("run", 1, 0) != DeclarationKey("run", 1, 4)
