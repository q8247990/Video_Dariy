from enum import Enum

import pytest

import src.domain.enums as enums_module
from src.domain.enums import (
    SUPPORTED_SCAN_SOURCE_TYPES,
    AnalysisPriority,
    ScanMode,
    SessionAnalysisStatus,
    SourceType,
    TaskStatus,
    TaskType,
    ValidationStatus,
)


@pytest.mark.parametrize(
    ("enum_type", "expected_members"),
    [
        (SourceType, {"LOCAL_DIRECTORY": "local_directory"}),
        (ValidationStatus, {"SUCCESS": "success", "FAILED": "failed"}),
        (
            TaskType,
            {
                "SESSION_BUILD": "session_build",
                "SESSION_ANALYSIS": "session_analysis",
                "DAILY_SUMMARY_GENERATION": "daily_summary_generation",
            },
        ),
        (ScanMode, {"HOT": "hot", "FULL": "full"}),
        (
            TaskStatus,
            {
                "PENDING": "pending",
                "RUNNING": "running",
                "SUCCESS": "success",
                "SKIPPED": "skipped",
                "FAILED": "failed",
                "TIMEOUT": "timeout",
                "CANCELLED": "cancelled",
            },
        ),
        (
            SessionAnalysisStatus,
            {
                "OPEN": "open",
                "SEALED": "sealed",
                "ANALYZING": "analyzing",
                "PARTIAL": "partial",
                "SUCCESS": "success",
                "FAILED": "failed",
            },
        ),
        (AnalysisPriority, {"HOT": "hot", "FULL": "full"}),
    ],
)
def test_domain_enum_members_match_database_contract(
    enum_type: type[Enum], expected_members: dict[str, str]
) -> None:
    # Given the persisted enum member contract supplied by the parametrized fixture.
    # When the domain enum is projected by member name and persisted value.
    actual_members = {member.name: member.value for member in enum_type}

    # Then neither member names nor their database-facing values have drifted.
    assert actual_members == expected_members


def test_domain_enum_class_identity_is_stable_across_import_forms() -> None:
    # Given TaskStatus imported directly and through its new module object.
    # When both import forms are resolved by Python.
    # Then they denote the same class defined in the new domain module.
    assert enums_module.TaskStatus is TaskStatus
    assert TaskStatus.__module__ == "src.domain.enums"


def test_supported_scan_source_types_uses_the_domain_source_type() -> None:
    # Given the public supported-source set.
    # When its members are compared with SourceType.
    # Then the derived set still contains the original domain enum member.
    assert SUPPORTED_SCAN_SOURCE_TYPES == {SourceType.LOCAL_DIRECTORY}
