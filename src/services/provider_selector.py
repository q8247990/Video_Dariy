from sqlalchemy.orm import Session

from src.models.llm_provider import LLMProvider

PROVIDER_TYPE_VISION = "vision_provider"
PROVIDER_TYPE_QA = "qa_provider"

_PROVIDER_TYPE_ALIASES = {
    PROVIDER_TYPE_VISION: PROVIDER_TYPE_VISION,
    "visionprovider": PROVIDER_TYPE_VISION,
    PROVIDER_TYPE_QA: PROVIDER_TYPE_QA,
    "qaprovider": PROVIDER_TYPE_QA,
    "aqprovider": PROVIDER_TYPE_QA,
}

_PROVIDER_TYPE_TO_CAPABILITY = {
    PROVIDER_TYPE_VISION: "supports_vision",
    PROVIDER_TYPE_QA: "supports_qa",
}

_PROVIDER_TYPE_TO_DEFAULT = {
    PROVIDER_TYPE_VISION: "is_default_vision",
    PROVIDER_TYPE_QA: "is_default_qa",
}


def normalize_provider_type(provider_type: str) -> str:
    normalized = _PROVIDER_TYPE_ALIASES.get(provider_type.strip().lower())
    if not normalized:
        raise ValueError(f"Unsupported provider_type: {provider_type}")
    return normalized


def capability_field_for_provider_type(provider_type: str) -> str:
    normalized_type = normalize_provider_type(provider_type)
    return _PROVIDER_TYPE_TO_CAPABILITY[normalized_type]


def default_field_for_provider_type(provider_type: str) -> str:
    normalized_type = normalize_provider_type(provider_type)
    return _PROVIDER_TYPE_TO_DEFAULT[normalized_type]


def derive_provider_type(*, supports_vision: bool, supports_qa: bool) -> str:
    """Single source for the legacy ``provider_type`` column.

    Vision wins only when the provider serves vision *and* not QA; every
    other reachable capability pair maps to QA. The only theoretical
    divergence from the historical ``set_default`` formula (which ignored
    ``supports_vision``) is ``(False, False)`` -- a pair every write path
    rejects before this helper is reached (see todo 39 notepad).
    """
    return PROVIDER_TYPE_VISION if supports_vision and not supports_qa else PROVIDER_TYPE_QA


def find_enabled_provider(db: Session, provider_type: str) -> LLMProvider | None:
    capability_field = capability_field_for_provider_type(provider_type)
    default_field = default_field_for_provider_type(provider_type)
    capability_column = getattr(LLMProvider, capability_field)
    default_column = getattr(LLMProvider, default_field)
    provider = (
        db.query(LLMProvider)
        .filter(
            capability_column.is_(True),
            LLMProvider.enabled.is_(True),
            default_column.is_(True),
        )
        .first()
    )
    if provider:
        return provider

    return (
        db.query(LLMProvider)
        .filter(capability_column.is_(True), LLMProvider.enabled.is_(True))
        .first()
    )


def find_required_enabled_provider(db: Session, provider_type: str) -> LLMProvider:
    provider = find_enabled_provider(db, provider_type)
    normalized_type = normalize_provider_type(provider_type)
    if not provider:
        raise ValueError(f"No enabled {normalized_type} found")
    return provider


def reset_other_default_providers(db: Session, provider: LLMProvider) -> None:
    """Clear ``default`` flags on sibling providers to guarantee a single default.

    Call after setting ``is_default_vision`` / ``is_default_qa`` on a
    provider during create / update. Keeps the "one default per
    capability" invariant.
    """
    if provider.is_default_vision:
        db.query(LLMProvider).filter(
            LLMProvider.supports_vision.is_(True),
            LLMProvider.id != provider.id,
        ).update({"is_default_vision": False})

    if provider.is_default_qa:
        db.query(LLMProvider).filter(
            LLMProvider.supports_qa.is_(True),
            LLMProvider.id != provider.id,
        ).update({"is_default_qa": False})
