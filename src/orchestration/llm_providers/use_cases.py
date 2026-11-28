from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.core.i18n import t
from src.core.provider_key_crypto import encrypt_provider_api_key
from src.domain.errors import DomainError
from src.models.llm_provider import LLMProvider
from src.orchestration.bootstrap import Container
from src.orchestration.llm_providers.frame_plan_validation import validate_image_frame_plan
from src.schemas.llm_provider import LLMProviderResponse, LLMProviderUsageDailyItem
from src.services.llm_provider_tester import check_provider_connectivity
from src.services.llm_qos import get_daily_usage_stats, provider_availability
from src.services.provider_selector import (
    PROVIDER_TYPE_QA,
    PROVIDER_TYPE_VISION,
    capability_field_for_provider_type,
    derive_provider_type,
    find_enabled_provider,
    reset_other_default_providers,
)

_VISION = "vision"
_QA = "qa"
_DEFAULT_MSG_KEY_BY_TYPE = {
    PROVIDER_TYPE_VISION: "provider.not_support_vision",
    PROVIDER_TYPE_QA: "provider.not_support_qa",
}


@dataclass
class ProviderMutationResult:
    error_code: int = 0
    error_message: str = ""
    provider: LLMProvider | None = None
    payload: dict | None = None


def _err(code: int, message: str) -> ProviderMutationResult:
    return ProviderMutationResult(error_code=code, error_message=message)


def _ok(provider: LLMProvider | None = None, payload: dict | None = None) -> ProviderMutationResult:
    return ProviderMutationResult(provider=provider, payload=payload)


def _check_requested_default_capabilities(
    *,
    dump: dict,
    supports_vision: bool,
    supports_qa: bool,
    locale: str,
) -> ProviderMutationResult | None:
    if dump.get("is_default_vision") and not supports_vision:
        return _err(4004, t(_DEFAULT_MSG_KEY_BY_TYPE[PROVIDER_TYPE_VISION], locale))
    if dump.get("is_default_qa") and not supports_qa:
        return _err(4004, t(_DEFAULT_MSG_KEY_BY_TYPE[PROVIDER_TYPE_QA], locale))
    return None


def _validate_update_constraints(
    *,
    dump: dict,
    provider: LLMProvider,
    locale: str,
    next_supports_vision: bool,
    next_supports_qa: bool,
    next_is_default_vision: bool,
    next_is_default_qa: bool,
) -> ProviderMutationResult | None:
    error = _check_any_capability(
        supports_vision=next_supports_vision, supports_qa=next_supports_qa, locale=locale
    )
    if error is None:
        error = _check_qa_tool_calling(dump, provider, locale, supports_qa=next_supports_qa)
    if error is None:
        error = _check_cannot_disable_default(
            is_default_vision=next_is_default_vision,
            supports_vision=next_supports_vision,
            is_default_qa=next_is_default_qa,
            supports_qa=next_supports_qa,
            enabled=dump.get("enabled"),
            locale=locale,
        )
    return error


def _ensure_provider_capabilities(dump: dict, locale: str) -> None:
    supports_vision = bool(dump.get("supports_vision", False))
    supports_qa = bool(dump.get("supports_qa", True))
    if not supports_vision and not supports_qa:
        raise DomainError(t("provider.capability_required", locale))
    if supports_qa and not bool(dump.get("supports_tool_calling", False)):
        raise DomainError(t("provider.qa_requires_tool_calling", locale))


def _check_any_capability(
    *, supports_vision: bool, supports_qa: bool, locale: str
) -> ProviderMutationResult | None:
    if supports_vision or supports_qa:
        return None
    return _err(4001, t("provider.capability_required", locale))


def _check_cannot_disable_default(
    *,
    is_default_vision: bool,
    supports_vision: bool,
    is_default_qa: bool,
    supports_qa: bool,
    enabled: object,
    locale: str,
) -> ProviderMutationResult | None:
    would_be_default = (is_default_vision and supports_vision) or (is_default_qa and supports_qa)
    if would_be_default and enabled is False:
        return _err(4003, t("provider.cannot_disable_default", locale))
    return None


def _check_qa_tool_calling(
    dump: dict, provider: LLMProvider, locale: str, *, supports_qa: bool
) -> ProviderMutationResult | None:
    if not supports_qa:
        return None
    if bool(dump.get("supports_tool_calling", provider.supports_tool_calling)):
        return None
    return _err(4001, t("provider.qa_requires_tool_calling", locale))


def _apply_legacy_fields(dump: dict) -> None:
    supports_vision = bool(dump.get("supports_vision", False))
    supports_qa = bool(dump.get("supports_qa", True))
    dump["provider_type"] = derive_provider_type(
        supports_vision=supports_vision, supports_qa=supports_qa
    )


def _set_provider_type_flag(dump: dict, provider: LLMProvider) -> None:
    final_supports_vision = bool(dump.get("supports_vision", provider.supports_vision))
    final_supports_qa = bool(dump.get("supports_qa", provider.supports_qa))
    dump["provider_type"] = derive_provider_type(
        supports_vision=final_supports_vision, supports_qa=final_supports_qa
    )


def create_provider_use_case(db: Session, dump: dict, locale: str) -> ProviderMutationResult:
    if not bool(dump.get("supports_vision", False)):
        dump["is_default_vision"] = False
    if not bool(dump.get("supports_qa", True)):
        dump["is_default_qa"] = False

    if dump.get("is_default_vision"):
        dump["supports_vision"] = True
        dump["enabled"] = True

    if dump.get("is_default_qa"):
        dump["supports_qa"] = True
        dump["enabled"] = True

    try:
        _ensure_provider_capabilities(dump, locale)
        validate_image_frame_plan(dump)
    except ValueError as exc:
        return _err(4001, str(exc))

    _apply_legacy_fields(dump)
    dump["api_key"] = encrypt_provider_api_key(dump["api_key"])

    provider = LLMProvider(**dump)
    db.add(provider)
    db.flush()
    reset_other_default_providers(db, provider)
    return _ok(provider=provider)


def update_provider_use_case(
    db: Session, id: int, dump: dict, locale: str
) -> ProviderMutationResult:
    provider = db.query(LLMProvider).filter(LLMProvider.id == id).first()
    if not provider:
        return _err(4002, t("provider.not_found", locale))

    if "api_key" in dump and dump["api_key"] is not None:
        dump["api_key"] = encrypt_provider_api_key(dump["api_key"])

    next_supports_vision = bool(dump.get("supports_vision", provider.supports_vision))
    next_supports_qa = bool(dump.get("supports_qa", provider.supports_qa))
    next_is_default_vision = bool(dump.get("is_default_vision", provider.is_default_vision))
    next_is_default_qa = bool(dump.get("is_default_qa", provider.is_default_qa))
    default_capability_error = _check_requested_default_capabilities(
        dump=dump,
        supports_vision=next_supports_vision,
        supports_qa=next_supports_qa,
        locale=locale,
    )

    if not next_supports_vision:
        dump["is_default_vision"] = False
    if not next_supports_qa:
        dump["is_default_qa"] = False

    if next_is_default_vision:
        dump["supports_vision"] = True
        dump["enabled"] = True

    if next_is_default_qa:
        dump["supports_qa"] = True
        dump["enabled"] = True

    constraint_error = default_capability_error or _validate_update_constraints(
        dump=dump,
        provider=provider,
        locale=locale,
        next_supports_vision=bool(dump.get("supports_vision", provider.supports_vision)),
        next_supports_qa=bool(dump.get("supports_qa", provider.supports_qa)),
        next_is_default_vision=next_is_default_vision,
        next_is_default_qa=next_is_default_qa,
    )
    if constraint_error is not None:
        return constraint_error

    try:
        validate_image_frame_plan(
            {"extra_config_json": dump.get("extra_config_json", provider.extra_config_json)}
        )
    except ValueError as exc:
        return _err(4001, str(exc))

    _set_provider_type_flag(dump, provider)
    for key, value in dump.items():
        setattr(provider, key, value)
    db.flush()
    reset_other_default_providers(db, provider)
    return _ok(provider=provider)


def delete_provider_use_case(db: Session, id: int, locale: str) -> ProviderMutationResult:
    provider = db.query(LLMProvider).filter(LLMProvider.id == id).first()
    if provider is None:
        return _ok()

    if provider.is_default_vision or provider.is_default_qa:
        return _err(4003, t("provider.cannot_delete_default", locale))

    active_vision = find_enabled_provider(db, PROVIDER_TYPE_VISION)
    active_qa = find_enabled_provider(db, PROVIDER_TYPE_QA)
    in_use_roles: list[str] = []
    if active_vision and active_vision.id == provider.id:
        in_use_roles.append(_VISION)
    if active_qa and active_qa.id == provider.id:
        in_use_roles.append(_QA)

    if in_use_roles:
        role_text = ", ".join(in_use_roles)
        return _err(4004, t("provider.in_use", locale, roles=role_text))

    try:
        db.delete(provider)
        db.commit()
    except IntegrityError:
        db.rollback()
        return _err(4005, t("provider.has_references", locale))
    return _ok()


def test_provider_use_case(
    db: Session, id: int, locale: str, container: Container
) -> ProviderMutationResult:
    provider = db.query(LLMProvider).filter(LLMProvider.id == id).first()
    if not provider:
        return _err(4002, t("provider.not_found", locale))

    result = check_provider_connectivity(
        provider,
        locale=locale,
        llm_factory=container.llm_factory,
    )

    provider.supports_vision = result.supports_vision
    provider.supports_tool_calling = result.supports_tool_calling
    provider.last_test_status = "success" if result.success else "failed"
    provider.last_test_message = result.message
    provider.last_test_at = datetime.now(timezone.utc)

    return _ok(
        payload={
            "success": result.success,
            "message": result.message,
            "last_test_status": provider.last_test_status,
            "last_test_message": provider.last_test_message,
            "last_test_at": provider.last_test_at,
            "supports_vision": provider.supports_vision,
            "supports_tool_calling": provider.supports_tool_calling,
            "frame_plan": result.frame_plan,
        }
    )


# ---------------------------------------------------------------------------
# Read-side payloads and commit-aware HTTP wrappers (todo 50).
#
# The mutation primitives above stay flush-only: direct callers (unit tests)
# run them inside their own transactions. The ``*_payload`` wrappers own the
# endpoint transaction (commit + refresh on success only) so the HTTP layer
# performs no ``db.commit()`` itself — same split as
# ``src/services/home_profile.py``.
# ---------------------------------------------------------------------------


@dataclass
class ProviderListResult:
    error_code: int = 0
    error_message: str = ""
    items: list[LLMProviderResponse] = field(default_factory=list)
    total: int = 0


def _provider_response_builder(provider: LLMProvider) -> dict[str, Any]:
    """Masked provider schema enriched with live availability fields."""
    availability_status, availability_message = provider_availability(provider)
    payload = LLMProviderResponse.model_validate(provider).model_dump()
    payload.update(
        availability_status=availability_status,
        availability_message=availability_message,
    )
    return payload


def list_providers_payload(
    db: Session,
    *,
    page: int,
    page_size: int,
    provider_type: str | None = None,
    enabled: bool | None = None,
) -> ProviderListResult:
    """Filter, count and page the provider table; build the list payload.

    Reproduces the legacy ``api.pagination.paginate`` shape exactly
    (``count()`` then ``offset/limit``, no ORDER BY — insertion order is the
    frozen contract). An unsupported ``provider_type`` filter maps to
    business code 4001 (``BusinessCode.CONFLICT``) with an empty page, as the
    inline endpoint did before.
    """
    query = db.query(LLMProvider)
    if provider_type:
        try:
            capability_field = capability_field_for_provider_type(provider_type)
        except ValueError as exc:
            return ProviderListResult(error_code=4001, error_message=str(exc))
        capability_column = getattr(LLMProvider, capability_field)
        query = query.filter(capability_column.is_(True))
    if enabled is not None:
        query = query.filter(LLMProvider.enabled == enabled)

    total = query.count()
    rows = query.offset((page - 1) * page_size).limit(page_size).all()
    return ProviderListResult(
        items=[LLMProviderResponse.model_validate(_provider_response_builder(row)) for row in rows],
        total=total,
    )


def daily_usage_payload(db: Session, days: int) -> list[LLMProviderUsageDailyItem]:
    """Clamp the usage window (1..30 days) and aggregate the LLMUsage ledger."""
    safe_days = min(max(days, 1), 30)
    items = get_daily_usage_stats(db, days=safe_days)
    return [LLMProviderUsageDailyItem.model_validate(item) for item in items]


def create_provider_payload(db: Session, dump: dict, locale: str) -> ProviderMutationResult:
    """Create + commit + refresh so the endpoint only maps the envelope."""
    result = create_provider_use_case(db, dump, locale)
    if result.error_code == 0 and result.provider is not None:
        db.commit()
        db.refresh(result.provider)
    return result


def update_provider_payload(
    db: Session, id: int, dump: dict, locale: str
) -> ProviderMutationResult:
    """Update + commit + refresh so the endpoint only maps the envelope."""
    result = update_provider_use_case(db, id, dump, locale)
    if result.error_code == 0 and result.provider is not None:
        db.commit()
        db.refresh(result.provider)
    return result


def test_provider_payload(
    db: Session, id: int, locale: str, container: Container
) -> ProviderMutationResult:
    """Run the probe and persist the test outcome in one commit.

    Mirrors the legacy endpoint ordering exactly: the payload dict is built
    from the provider attributes before ``db.commit()`` and is never read
    back after the commit (no ``refresh``).
    """
    result = test_provider_use_case(db, id, locale, container)
    if result.error_code == 0:
        db.commit()
    return result
