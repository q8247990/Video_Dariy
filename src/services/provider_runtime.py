"""Single runtime for provider selection, validation, and gateway construction.

``VISION`` deliberately covers both session analysis and entity-appearance
 generation: both use the same enabled vision provider, gateway kwargs, and
lack of an in-runtime quota check. Their missing-provider surfaces differ, so
analysis uses :func:`resolve_provider` directly (preserving ``ValueError``),
while the appearance use case keeps its optional lookup / business-code 5000
mapping and passes the selected provider to :func:`build_gateway` or
:func:`open_runtime`.

``SUMMARY`` selection is available for the existing claim stage, but its quota
check remains in that stage. ``PROBE`` always requires a caller-supplied
provider and never performs selection, capability validation, or quota checks.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum

from sqlalchemy.orm import Session

from src.core.provider_key_crypto import decrypt_provider_api_key
from src.models.llm_provider import LLMProvider
from src.ports.llm_gateway import LLMGatewayFactoryPort, LLMGatewayPort
from src.services.llm_qos import enforce_token_quota
from src.services.provider_selector import (
    PROVIDER_TYPE_QA,
    PROVIDER_TYPE_VISION,
    find_enabled_provider,
    find_required_enabled_provider,
)


class QAProviderNotConfiguredError(ValueError):
    """QA cannot run because its provider is absent or lacks tool calling."""


class ProviderPurpose(str, Enum):
    """Call-site purpose whose historical provider contract must be preserved."""

    VISION = "vision"
    QA = "qa"
    SUMMARY = "summary"
    PROBE = "probe"


ProviderLookup = Callable[[Session, str], LLMProvider]


@dataclass(frozen=True)
class ProviderPurposeSpec:
    """Declarative per-purpose differences; shared sequencing stays in the runtime."""

    provider_type: str | None
    lookup: ProviderLookup | None
    requires_tool_calling: bool = False
    checks_quota: bool = False
    passes_tool_calling_to_factory: bool = False


def _find_qa_provider(db: Session, provider_type: str) -> LLMProvider:
    provider = find_enabled_provider(db, provider_type)
    if provider is None:
        raise QAProviderNotConfiguredError("No QA provider configured")
    return provider


PURPOSE_SPECS: Mapping[ProviderPurpose, ProviderPurposeSpec] = {
    ProviderPurpose.VISION: ProviderPurposeSpec(
        provider_type=PROVIDER_TYPE_VISION,
        lookup=find_required_enabled_provider,
    ),
    ProviderPurpose.QA: ProviderPurposeSpec(
        provider_type=PROVIDER_TYPE_QA,
        lookup=_find_qa_provider,
        requires_tool_calling=True,
        checks_quota=True,
        passes_tool_calling_to_factory=True,
    ),
    ProviderPurpose.SUMMARY: ProviderPurposeSpec(
        provider_type=PROVIDER_TYPE_QA,
        lookup=find_required_enabled_provider,
    ),
    ProviderPurpose.PROBE: ProviderPurposeSpec(
        provider_type=None,
        lookup=None,
    ),
}


def resolve_provider(db: Session, purpose: ProviderPurpose) -> LLMProvider:
    """Resolve a provider with the same lookup and exception as its old call site."""

    spec = PURPOSE_SPECS[purpose]
    if spec.lookup is None or spec.provider_type is None:
        raise ValueError(f"{purpose.value} provider must be supplied by the caller")
    return spec.lookup(db, spec.provider_type)


def ensure_usable(db: Session, provider: LLMProvider, purpose: ProviderPurpose) -> None:
    """Apply only the selected purpose's capability and quota checks, in that order."""

    spec = PURPOSE_SPECS[purpose]
    if spec.requires_tool_calling and not provider.supports_tool_calling:
        raise QAProviderNotConfiguredError("QA provider does not support tool calling")
    if spec.checks_quota:
        enforce_token_quota(db, provider)


def build_gateway(
    provider: LLMProvider,
    *,
    llm_factory: LLMGatewayFactoryPort,
    purpose: ProviderPurpose,
) -> LLMGatewayPort:
    """Decrypt once and reproduce the purpose's exact frozen factory kwargs."""

    spec = PURPOSE_SPECS[purpose]
    api_key = decrypt_provider_api_key(provider.api_key)
    if spec.passes_tool_calling_to_factory:
        return llm_factory.build(
            api_base_url=provider.api_base_url,
            api_key=api_key,
            model_name=provider.model_name,
            timeout_seconds=provider.timeout_seconds,
            supports_tool_calling=provider.supports_tool_calling,
        )
    return llm_factory.build(
        api_base_url=provider.api_base_url,
        api_key=api_key,
        model_name=provider.model_name,
        timeout_seconds=provider.timeout_seconds,
    )


def open_runtime(
    db: Session,
    purpose: ProviderPurpose,
    *,
    llm_factory: LLMGatewayFactoryPort,
    provider: LLMProvider | None = None,
) -> tuple[LLMGatewayPort, LLMProvider]:
    """Resolve (unless supplied), validate, then build without invoking the gateway."""

    selected = provider if provider is not None else resolve_provider(db, purpose)
    ensure_usable(db, selected, purpose)
    gateway = build_gateway(selected, llm_factory=llm_factory, purpose=purpose)
    return gateway, selected


__all__ = [
    "PURPOSE_SPECS",
    "ProviderPurpose",
    "ProviderPurposeSpec",
    "QAProviderNotConfiguredError",
    "build_gateway",
    "ensure_usable",
    "open_runtime",
    "resolve_provider",
]
