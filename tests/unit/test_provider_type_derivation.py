"""Todo 39: characterisation of the legacy ``provider_type`` column.

Every reachable ``(supports_vision, supports_qa)`` pair is driven through the
real provider mutation use cases (create / update / set-default), and the
persisted ``provider_type`` is asserted. These tests lock what the UI and the
capability checks actually see, independent of how the value is derived.

Truth table (see the architecture-refactor-2026-11 notepad):

| supports_vision | supports_qa | provider_type |
|-----------------|-------------|---------------|
| False           | False       | unreachable (rejected by every write path) |
| False           | True        | qa_provider   |
| True            | False       | vision_provider |
| True            | True        | qa_provider   |
"""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from src.models.llm_provider import LLMProvider
from src.orchestration.llm_providers import (
    create_provider_use_case,
    set_default_provider_use_case,
    update_provider_use_case,
)
from src.services.provider_selector import (
    PROVIDER_TYPE_QA,
    PROVIDER_TYPE_VISION,
    derive_provider_type,
)

_REACHABLE_PAIRS = [
    (False, True, PROVIDER_TYPE_QA),
    (True, False, PROVIDER_TYPE_VISION),
    (True, True, PROVIDER_TYPE_QA),
]


def _create_dump(
    *,
    name: str,
    supports_vision: bool,
    supports_qa: bool,
    supports_tool_calling: bool = True,
) -> dict:
    return {
        "provider_name": name,
        "api_base_url": "https://example.com/v1",
        "api_key": "dummy",
        "model_name": "m",
        "timeout_seconds": 30,
        "retry_count": 1,
        "enabled": True,
        "supports_vision": supports_vision,
        "supports_qa": supports_qa,
        "supports_tool_calling": supports_tool_calling,
    }


@pytest.mark.parametrize(("supports_vision", "supports_qa", "expected"), _REACHABLE_PAIRS)
def test_create_persists_characterised_provider_type(
    pg_db: Session,
    supports_vision: bool,
    supports_qa: bool,
    expected: str,
) -> None:
    result = create_provider_use_case(
        pg_db,
        _create_dump(name="c", supports_vision=supports_vision, supports_qa=supports_qa),
        "zh-CN",
    )

    assert result.error_code == 0, result.error_message
    assert result.provider is not None
    assert result.provider.provider_type == expected
    stored = pg_db.query(LLMProvider).filter(LLMProvider.id == result.provider.id).first()
    assert stored is not None
    assert stored.provider_type == expected


@pytest.mark.parametrize(("supports_vision", "supports_qa", "expected"), _REACHABLE_PAIRS)
def test_update_persists_characterised_provider_type(
    pg_db: Session,
    supports_vision: bool,
    supports_qa: bool,
    expected: str,
) -> None:
    created = create_provider_use_case(
        pg_db,
        _create_dump(name="u", supports_vision=True, supports_qa=True),
        "zh-CN",
    )
    assert created.provider is not None

    result = update_provider_use_case(
        pg_db,
        created.provider.id,
        {"supports_vision": supports_vision, "supports_qa": supports_qa},
        "zh-CN",
    )

    assert result.error_code == 0, result.error_message
    assert result.provider is not None
    assert result.provider.provider_type == expected
    stored = pg_db.query(LLMProvider).filter(LLMProvider.id == created.provider.id).first()
    assert stored is not None
    assert stored.provider_type == expected


@pytest.mark.parametrize(
    ("initial_vision", "initial_qa", "target_type", "expected"),
    [
        (False, True, "qa_provider", PROVIDER_TYPE_QA),
        (True, False, "vision_provider", PROVIDER_TYPE_VISION),
        (True, True, "qa_provider", PROVIDER_TYPE_QA),
        (True, True, "vision_provider", PROVIDER_TYPE_QA),
    ],
)
def test_set_default_persists_characterised_provider_type(
    pg_db: Session,
    initial_vision: bool,
    initial_qa: bool,
    target_type: str,
    expected: str,
) -> None:
    """Site 3 used to ignore ``supports_vision``; on every reachable pair its
    output is unchanged (``supports_qa`` is True for the QA target and
    ``supports_vision`` is True for the vision target)."""
    created = create_provider_use_case(
        pg_db,
        _create_dump(name="d", supports_vision=initial_vision, supports_qa=initial_qa),
        "zh-CN",
    )
    assert created.provider is not None

    result = set_default_provider_use_case(pg_db, created.provider.id, target_type, "zh-CN")

    assert result.error_code == 0, result.error_message
    assert result.provider is not None
    assert result.provider.provider_type == expected


@pytest.mark.parametrize("entrypoint", ["create", "update", "set_default"])
def test_no_capability_pair_is_rejected_not_persisted(pg_db: Session, entrypoint: str) -> None:
    """``(False, False)`` is unreachable: every write path returns an error and
    never persists a provider with both capabilities off."""
    if entrypoint == "create":
        result = create_provider_use_case(
            pg_db, _create_dump(name="x", supports_vision=False, supports_qa=False), "zh-CN"
        )
        assert result.error_code == 4001
        assert result.provider is None
        assert pg_db.query(LLMProvider).filter(LLMProvider.provider_name == "x").first() is None
        return

    created = create_provider_use_case(
        pg_db, _create_dump(name="x", supports_vision=True, supports_qa=True), "zh-CN"
    )
    assert created.provider is not None
    assert created.provider.provider_type == PROVIDER_TYPE_QA

    if entrypoint == "update":
        result = update_provider_use_case(
            pg_db,
            created.provider.id,
            {"supports_vision": False, "supports_qa": False},
            "zh-CN",
        )
        assert result.error_code != 0
    else:
        # set-default requires the target capability to already be on, so a
        # provider with both capabilities off can never be selected at all.
        provider = created.provider
        provider.supports_vision = False
        provider.supports_qa = False
        pg_db.flush()
        for target in (PROVIDER_TYPE_VISION, PROVIDER_TYPE_QA):
            result = set_default_provider_use_case(pg_db, provider.id, target, "zh-CN")
            assert result.error_code == 4004
    stored = pg_db.query(LLMProvider).filter(LLMProvider.id == created.provider.id).first()
    assert stored is not None
    assert stored.provider_type == PROVIDER_TYPE_QA


def test_derive_provider_type_truth_table() -> None:
    """Direct truth-table lock (including the unreachable ``(False, False)``)."""
    assert derive_provider_type(supports_vision=False, supports_qa=False) == PROVIDER_TYPE_QA
    assert derive_provider_type(supports_vision=False, supports_qa=True) == PROVIDER_TYPE_QA
    assert derive_provider_type(supports_vision=True, supports_qa=False) == PROVIDER_TYPE_VISION
    assert derive_provider_type(supports_vision=True, supports_qa=True) == PROVIDER_TYPE_QA
