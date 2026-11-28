"""Typed registry and persistence boundary for runtime system configuration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Final, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.i18n import DEFAULT_LOCALE as FALLBACK_LOCALE
from src.core.i18n import reload_catalogs
from src.models.system_config import SystemConfig

DAILY_SUMMARY_SCHEDULE: Final = "daily_summary_schedule"
DAILY_SUMMARY_TIME: Final = "daily_summary_time"
SCAN_INTERVAL_SECONDS: Final = "scan_interval_seconds"
SCAN_HOT_WINDOW_HOURS: Final = "scan_hot_window_hours"


TAG_RECOMMENDATION_ENABLED: Final = "tag_recommendation_enabled"
MCP_ENABLED: Final = "mcp_enabled"
MCP_TOKEN: Final = "mcp_token"
HOME_PROFILE_INITIALIZED: Final = "home_profile_initialized"
DEFAULT_LOCALE: Final = "default_locale"
LLM_DAILY_TOKEN_QUOTA_GLOBAL: Final = "llm_daily_token_quota_global"
LLM_DAILY_TOKEN_QUOTA_PER_PROVIDER: Final = "llm_daily_token_quota_per_provider"
MEDIA_MANIFEST_TTL_SECONDS: Final = "media_manifest_ttl_seconds"
MEDIA_SEGMENT_TTL_SECONDS: Final = "media_segment_ttl_seconds"
MEDIA_ENTITY_IMAGE_TTL_SECONDS: Final = "media_entity_image_ttl_seconds"
HOME_TIMEZONE: Final = "home_timezone"

FRAME_SAMPLER_ENABLED: Final = "frame_sampler_enabled"
FRAME_SAMPLER_URL: Final = "frame_sampler_url"
FRAME_SAMPLER_TIMEOUT_SECONDS: Final = "frame_sampler_timeout_seconds"
FRAME_SAMPLING_SESSION_FRAME_LIMIT: Final = "frame_sampling_session_frame_limit"


class SystemConfigValidationError(ValueError):
    """Raised when an update is not part of the typed configuration contract."""


@dataclass(frozen=True, slots=True)
class ConfigDefinition:
    """One validated configuration key with a typed default."""

    default: str | int | float | bool
    parser: Callable[[Any], str | int | float | bool]


def _string(value: Any) -> str:
    if not isinstance(value, str):
        raise SystemConfigValidationError("configuration value must be a string")
    text = value.strip()
    if not text:
        raise SystemConfigValidationError("configuration value must not be blank")
    return text


def _optional_string(value: Any) -> str:
    if not isinstance(value, str):
        raise SystemConfigValidationError("configuration value must be a string")
    return value.strip()


def _iana_timezone(value: Any) -> str:
    timezone_name = _string(value)
    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as error:
        raise SystemConfigValidationError("configuration value must be an IANA timezone") from error
    return timezone_name


def _bool(value: Any) -> bool:
    if not isinstance(value, bool):
        raise SystemConfigValidationError("configuration value must be a boolean")
    return value


def _positive_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise SystemConfigValidationError("configuration value must be a positive integer")
    return int(value)


def _non_negative_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SystemConfigValidationError("configuration value must be a non-negative integer")
    return int(value)


REGISTRY: Final[dict[str, ConfigDefinition]] = {
    DAILY_SUMMARY_SCHEDULE: ConfigDefinition("10:00", _string),
    SCAN_INTERVAL_SECONDS: ConfigDefinition(300, _positive_int),
    SCAN_HOT_WINDOW_HOURS: ConfigDefinition(24, _positive_int),
    TAG_RECOMMENDATION_ENABLED: ConfigDefinition(False, _bool),
    MCP_ENABLED: ConfigDefinition(True, _bool),
    MCP_TOKEN: ConfigDefinition("", _optional_string),
    HOME_PROFILE_INITIALIZED: ConfigDefinition(False, _bool),
    DEFAULT_LOCALE: ConfigDefinition("zh-CN", _string),
    LLM_DAILY_TOKEN_QUOTA_GLOBAL: ConfigDefinition(0, _non_negative_int),
    LLM_DAILY_TOKEN_QUOTA_PER_PROVIDER: ConfigDefinition(0, _non_negative_int),
    MEDIA_MANIFEST_TTL_SECONDS: ConfigDefinition(1_800, _positive_int),
    MEDIA_SEGMENT_TTL_SECONDS: ConfigDefinition(1_800, _positive_int),
    MEDIA_ENTITY_IMAGE_TTL_SECONDS: ConfigDefinition(1_800, _positive_int),
    HOME_TIMEZONE: ConfigDefinition("Asia/Shanghai", _iana_timezone),
    FRAME_SAMPLER_ENABLED: ConfigDefinition(False, _bool),
    FRAME_SAMPLER_URL: ConfigDefinition("", _optional_string),
    FRAME_SAMPLER_TIMEOUT_SECONDS: ConfigDefinition(120, _positive_int),
    FRAME_SAMPLING_SESSION_FRAME_LIMIT: ConfigDefinition(0, _non_negative_int),
}


def validate_updates(updates: dict[str, Any]) -> dict[str, str | int | float | bool]:
    """Normalize legacy aliases and parse every API update before persistence."""
    normalized = dict(updates)
    legacy_value = normalized.pop(DAILY_SUMMARY_TIME, None)
    if legacy_value is not None and DAILY_SUMMARY_SCHEDULE not in normalized:
        normalized[DAILY_SUMMARY_SCHEDULE] = legacy_value
    parsed: dict[str, str | int | float | bool] = {}
    for key, value in normalized.items():
        definition = REGISTRY.get(key)
        if definition is None:
            raise SystemConfigValidationError(f"unknown system configuration key: {key}")
        parsed[key] = definition.parser(value)
    return parsed


def get_config(db: Session, key: str) -> str | int | float | bool:
    """Read a registered setting with legacy database values parsed at this boundary."""
    return get_configs(db, (key,))[key]


def get_mcp_token(db: Session) -> str:
    """Resolve the configured MCP token, falling back to the environment value."""
    token = str(get_config(db, MCP_TOKEN)).strip()
    if not token:
        return settings.MCP_TOKEN
    return token


def get_configs(db: Session, keys: Iterable[str]) -> dict[str, str | int | float | bool]:
    """Read several registered settings in one query.

    Use this instead of calling :func:`get_config` repeatedly when a request
    needs more than one key.
    """
    requested = list(dict.fromkeys(keys))
    definitions: dict[str, ConfigDefinition] = {}
    for key in requested:
        definition = REGISTRY.get(key)
        if definition is None:
            raise SystemConfigValidationError(f"unknown system configuration key: {key}")
        definitions[key] = definition

    rows = db.query(SystemConfig).filter(SystemConfig.config_key.in_(requested)).all()
    stored = {row.config_key: row.config_value for row in rows}

    result: dict[str, str | int | float | bool] = {}
    for key, definition in definitions.items():
        raw = stored.get(key)
        result[key] = definition.default if raw is None else definition.parser(raw)
    return result


def set_config(db: Session, key: str, value: Any) -> None:
    """Persist one validated runtime setting."""
    parsed = validate_updates({key: value})[key]
    row = db.query(SystemConfig).filter(SystemConfig.config_key == key).first()
    if row is None:
        db.add(SystemConfig(config_key=key, config_value=parsed))
    else:
        row.config_value = parsed


#: Keys whose raw values must never serialise back to a browser session.
#: The client only learns whether one is configured (``mcp_token_set``);
#: writes stay one-way.
REDACTED_CONFIG_KEYS: Final[frozenset[str]] = frozenset({MCP_TOKEN})


def masked_configs(db: Session) -> dict[str, str | int | float | bool]:
    """Build the admin settings payload: every registered key, secrets redacted.

    An empty stored ``default_locale`` falls back to the core i18n default.
    The raw MCP token key is dropped entirely (mask = key absent) and replaced
    by the boolean ``mcp_token_set``.
    """
    result = get_configs(db, REGISTRY)
    if not result[DEFAULT_LOCALE]:
        result[DEFAULT_LOCALE] = FALLBACK_LOCALE

    result["mcp_token_set"] = bool(get_mcp_token(db).strip())
    for key in REDACTED_CONFIG_KEYS:
        result.pop(key, None)
    return result


def apply_updates(db: Session, raw_updates: dict[str, Any]) -> None:
    """Validate and persist one admin update in a single commit.

    Raises :class:`SystemConfigValidationError` (before any write) for unknown
    keys or mistyped values. When the update touches ``default_locale``, the
    i18n catalogs are reloaded after the commit so following requests see it.
    """
    updates = validate_updates(raw_updates)
    locale_changed = DEFAULT_LOCALE in updates
    for key, value in updates.items():
        set_config(db, key, value)

    db.commit()

    if locale_changed:
        reload_catalogs()
