import io
import logging
import os
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.i18n import t
from src.domain.errors import DomainError
from src.models.home_entity_profile import HomeEntityProfile
from src.models.home_profile import HomeProfile
from src.schemas.home_profile import (
    AGE_GROUP_OPTIONS,
    ENTITY_TYPE_OPTIONS,
    FAMILY_TAG_OPTIONS,
    FOCUS_POINT_PRESETS,
    MEMBER_ROLE_OPTIONS,
    PET_ROLE_OPTIONS,
    SYSTEM_STYLE_OPTIONS,
    FocusPointItem,
    HomeEntityResponse,
    HomeEntityUpdate,
    HomeProfileResponse,
    HomeProfileUpsert,
    coerce_focus_points,
)
from src.services.media_signing import capability_url
from src.services.system_config_registry import (
    HOME_PROFILE_INITIALIZED,
    MEDIA_ENTITY_IMAGE_TTL_SECONDS,
    get_config,
    set_config,
)

logger = logging.getLogger(__name__)

# Business codes mirroring ``src.api.error_status.BusinessCode``. The services
# layer returns raw ints (same convention as
# ``orchestration/home_profile/use_case_vision.py``) so it never imports from
# the transport layer. Values are frozen HTTP contracts:
# 4000→400, 4002→404, 4004→409, 5000→500 via ``ResponseStatusMiddleware``.
_CODE_VALIDATION_ERROR = 4000
_CODE_NOT_FOUND = 4002
_CODE_NO_IMAGE = 4004
_CODE_IMAGE_PROCESS_FAILED = 5000

#: Entity avatar inputs accepted by the upload endpoint.
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
MAX_IMAGE_SIZE = 10 * 1024 * 1024
IMAGE_MAX_SIDE = 512


def get_or_create_home_profile(db: Session) -> HomeProfile:
    profile = db.query(HomeProfile).order_by(HomeProfile.id.asc()).first()
    if profile:
        return profile

    profile = HomeProfile(
        home_name="我的家庭",
        family_tags_json=[],
        focus_points_json=[],
        system_style="family_companion",
        style_preference_text="",
        assistant_name="家庭助手",
        home_note="",
    )
    db.add(profile)
    db.flush()
    db.refresh(profile)
    return profile


def save_home_profile(db: Session, payload: HomeProfileUpsert) -> HomeProfile:
    profile = get_or_create_home_profile(db)
    profile.home_name = payload.home_name
    profile.family_tags_json = payload.family_tags
    profile.focus_points_json = [item.model_dump() for item in payload.focus_points]
    profile.system_style = payload.system_style
    profile.style_preference_text = payload.style_preference_text
    profile.assistant_name = payload.assistant_name
    profile.home_note = payload.home_note
    db.flush()
    db.refresh(profile)
    return profile


def list_entities(
    db: Session,
    entity_type: str | None = None,
    include_disabled: bool = False,
) -> list[HomeEntityProfile]:
    query = db.query(HomeEntityProfile)
    if entity_type:
        query = query.filter(HomeEntityProfile.entity_type == entity_type)
    if not include_disabled:
        query = query.filter(HomeEntityProfile.is_enabled.is_(True))
    return query.order_by(HomeEntityProfile.sort_order.asc(), HomeEntityProfile.id.asc()).all()


def get_entity_by_id(db: Session, entity_id: int) -> HomeEntityProfile | None:
    return db.query(HomeEntityProfile).filter(HomeEntityProfile.id == entity_id).first()


def create_member(db: Session, payload: dict[str, Any]) -> HomeEntityProfile:
    _validate_role_type("member", payload.get("role_type"))
    _validate_age_group(payload.get("age_group"))
    entity = HomeEntityProfile(entity_type="member", **payload)
    db.add(entity)
    db.flush()
    db.refresh(entity)
    return entity


def create_pet(db: Session, payload: dict[str, Any]) -> HomeEntityProfile:
    _validate_role_type("pet", payload.get("role_type"))
    _validate_age_group(payload.get("age_group"))
    entity = HomeEntityProfile(entity_type="pet", **payload)
    db.add(entity)
    db.flush()
    db.refresh(entity)
    return entity


def update_entity(
    db: Session, entity_id: int, payload: HomeEntityUpdate
) -> HomeEntityProfile | None:
    entity = get_entity_by_id(db, entity_id)
    if entity is None:
        return None

    update_data = payload.model_dump(exclude_unset=True)
    role_type = update_data.get("role_type")
    if role_type is not None:
        _validate_role_type(entity.entity_type, role_type)

    if "age_group" in update_data:
        _validate_age_group(update_data.get("age_group"))

    if entity.entity_type == "member" and "breed" in update_data and update_data.get("breed"):
        raise DomainError("member does not support breed")

    for key, value in update_data.items():
        setattr(entity, key, value)

    db.flush()
    db.refresh(entity)
    return entity


def disable_entity(db: Session, entity_id: int) -> bool:
    entity = get_entity_by_id(db, entity_id)
    if entity is None:
        return False
    entity.is_enabled = False
    db.flush()
    return True


def _focus_display(item: FocusPointItem) -> str:
    return f"{item.label}（{item.description}）" if item.description else item.label


def build_home_context(db: Session) -> dict[str, Any]:
    profile = get_or_create_home_profile(db)
    members = list_entities(db, entity_type="member")
    pets = list_entities(db, entity_type="pet")
    focus_items = [item for item in coerce_focus_points(profile.focus_points_json) if item.enabled]

    return {
        "home_profile": {
            "id": profile.id,
            "home_name": profile.home_name,
            "family_tags": profile.family_tags_json or [],
            "focus_points": [_focus_display(item) for item in focus_items],
            "focus_items": [item.model_dump() for item in focus_items],
            "system_style": profile.system_style,
            "style_preference_text": profile.style_preference_text,
            "assistant_name": profile.assistant_name,
            "home_note": profile.home_note,
            "created_at": profile.created_at,
            "updated_at": profile.updated_at,
        },
        "members": [HomeEntityResponse.model_validate(item).model_dump() for item in members],
        "pets": [HomeEntityResponse.model_validate(item).model_dump() for item in pets],
    }


def get_options() -> dict[str, Any]:
    return {
        "family_tags": sorted(FAMILY_TAG_OPTIONS),
        "focus_points": [dict(item) for item in FOCUS_POINT_PRESETS],
        "system_styles": sorted(SYSTEM_STYLE_OPTIONS),
        "entity_types": sorted(ENTITY_TYPE_OPTIONS),
        "member_roles": sorted(MEMBER_ROLE_OPTIONS),
        "pet_roles": sorted(PET_ROLE_OPTIONS),
        "age_groups": sorted(AGE_GROUP_OPTIONS),
    }


@dataclass(frozen=True)
class EntityActionResult:
    """Outcome of an entity mutation routed through this service.

    ``code`` follows the shared business-code convention (0 = success,
    ``4002`` entity not found, ``4000`` image validation rejected,
    ``5000`` image processing failure); ``entity`` is the refreshed
    response model on success.
    """

    code: int = 0
    message: str = ""
    entity: HomeEntityResponse | None = None


@dataclass(frozen=True)
class EntityImageResult:
    """Outcome of an entity image lookup: business ``code`` or file ``path``."""

    code: int = 0
    message: str = ""
    path: str | None = None


def entity_image_path(entity_id: int) -> str:
    return os.path.join(settings.ENTITY_IMAGE_ROOT, f"entity_{entity_id}.jpg")


def entity_image_ttl_seconds(db: Session) -> int:
    return int(get_config(db, MEDIA_ENTITY_IMAGE_TTL_SECONDS))


def entity_image_url(entity_id: int, ttl_seconds: int) -> str:
    return capability_url(
        f"{settings.API_V1_STR}/home-profile/entities/{entity_id}/image",
        "image",
        entity_id,
        ttl_seconds,
    )


def build_entity_response(entity: HomeEntityProfile, ttl_seconds: int) -> HomeEntityResponse:
    data = HomeEntityResponse.model_validate(entity)
    if entity.image_path and os.path.exists(entity.image_path):
        data.image_url = entity_image_url(entity.id, ttl_seconds)
    return data


def build_profile_response(profile: HomeProfile) -> HomeProfileResponse:
    return HomeProfileResponse.model_validate(
        {
            "id": profile.id,
            "home_name": profile.home_name,
            "family_tags": profile.family_tags_json or [],
            "focus_points": profile.focus_points_json or [],
            "system_style": profile.system_style,
            "style_preference_text": profile.style_preference_text,
            "assistant_name": profile.assistant_name,
            "home_note": profile.home_note,
            "created_at": profile.created_at,
            "updated_at": profile.updated_at,
        }
    )


def get_profile_payload(db: Session) -> HomeProfileResponse:
    """Lazily create the default profile, persist it, and project it."""

    profile = get_or_create_home_profile(db)
    db.commit()
    return build_profile_response(profile)


def put_profile_payload(db: Session, payload: HomeProfileUpsert) -> HomeProfileResponse:
    """Write the validated profile, mark onboarding done, and project it."""

    profile = save_home_profile(db, payload)
    set_config(db, HOME_PROFILE_INITIALIZED, True)
    db.commit()
    db.refresh(profile)
    return build_profile_response(profile)


def list_entity_payloads(
    db: Session,
    entity_type: str | None = None,
    include_disabled: bool = False,
) -> list[HomeEntityResponse]:
    entities = list_entities(db, entity_type=entity_type, include_disabled=include_disabled)
    ttl_seconds = entity_image_ttl_seconds(db)
    return [build_entity_response(item, ttl_seconds) for item in entities]


def create_member_payload(db: Session, payload: dict[str, Any]) -> HomeEntityResponse:
    entity = create_member(db, payload)
    db.commit()
    return build_entity_response(entity, entity_image_ttl_seconds(db))


def create_pet_payload(db: Session, payload: dict[str, Any]) -> HomeEntityResponse:
    entity = create_pet(db, payload)
    db.commit()
    return build_entity_response(entity, entity_image_ttl_seconds(db))


def update_entity_payload(
    db: Session, entity_id: int, payload: HomeEntityUpdate, locale: str
) -> EntityActionResult:
    entity = update_entity(db, entity_id, payload)
    db.commit()
    if entity is None:
        return EntityActionResult(code=_CODE_NOT_FOUND, message=t("entity.not_found", locale))
    return EntityActionResult(entity=build_entity_response(entity, entity_image_ttl_seconds(db)))


def disable_entity_payload(db: Session, entity_id: int, locale: str) -> EntityActionResult:
    ok = disable_entity(db, entity_id)
    db.commit()
    if not ok:
        return EntityActionResult(code=_CODE_NOT_FOUND, message=t("entity.not_found", locale))
    return EntityActionResult()


def resolve_entity_image_file(db: Session, entity_id: int, locale: str) -> EntityImageResult:
    entity = get_entity_by_id(db, entity_id)
    if entity is None:
        return EntityImageResult(code=_CODE_NOT_FOUND, message=t("entity.not_found", locale))
    image_path = entity_image_path(entity_id)
    if not entity.image_path or not os.path.exists(image_path):
        return EntityImageResult(code=_CODE_NO_IMAGE, message=t("entity.no_image", locale))
    return EntityImageResult(path=image_path)


def store_entity_image(
    db: Session,
    entity_id: int,
    *,
    content_type: str | None,
    raw: bytes,
    locale: str,
) -> EntityActionResult:
    """Validate, resize and persist an uploaded avatar; bind it to the entity."""

    entity = get_entity_by_id(db, entity_id)
    if entity is None:
        return EntityActionResult(code=_CODE_NOT_FOUND, message=t("entity.not_found", locale))

    if content_type not in ALLOWED_IMAGE_TYPES:
        return EntityActionResult(
            code=_CODE_VALIDATION_ERROR,
            message=t("entity.unsupported_image_format", locale),
        )

    if len(raw) > MAX_IMAGE_SIZE:
        return EntityActionResult(
            code=_CODE_VALIDATION_ERROR,
            message=t("entity.image_too_large", locale),
        )

    try:
        save_path = _process_and_save_entity_image(raw, entity_id)
    except Exception as exc:
        logger.error("Failed to process image for entity %s: %s", entity_id, exc)
        return EntityActionResult(
            code=_CODE_IMAGE_PROCESS_FAILED,
            message=t("entity.image_process_failed", locale),
        )

    entity.image_path = save_path
    db.commit()
    db.refresh(entity)
    return EntityActionResult(entity=build_entity_response(entity, entity_image_ttl_seconds(db)))


def remove_entity_image_file(db: Session, entity_id: int, locale: str) -> EntityActionResult:
    entity = get_entity_by_id(db, entity_id)
    if entity is None:
        return EntityActionResult(code=_CODE_NOT_FOUND, message=t("entity.not_found", locale))

    if entity.image_path and os.path.exists(entity.image_path):
        try:
            os.remove(entity.image_path)
        except OSError as exc:
            logger.warning("Failed to delete image file for entity %s: %s", entity_id, exc)

    entity.image_path = None
    db.commit()
    db.refresh(entity)
    return EntityActionResult(entity=build_entity_response(entity, entity_image_ttl_seconds(db)))


def _process_and_save_entity_image(raw: bytes, entity_id: int) -> str:
    from PIL import Image

    img = Image.open(io.BytesIO(raw)).convert("RGB")
    w, h = img.size
    image_any = cast(Any, Image)
    resampling = image_any.Resampling.LANCZOS if hasattr(Image, "Resampling") else image_any.LANCZOS
    if max(w, h) > IMAGE_MAX_SIDE:
        ratio = IMAGE_MAX_SIDE / max(w, h)
        img = img.resize((int(w * ratio), int(h * ratio)), resampling)

    os.makedirs(settings.ENTITY_IMAGE_ROOT, exist_ok=True)
    save_path = entity_image_path(entity_id)
    img.save(save_path, "JPEG", quality=85)
    return save_path


def _validate_role_type(entity_type: str, role_type: str | None) -> None:
    if not role_type:
        raise DomainError("role_type is required")
    if entity_type == "member" and role_type not in MEMBER_ROLE_OPTIONS:
        raise DomainError("invalid member role_type")
    if entity_type == "pet" and role_type not in PET_ROLE_OPTIONS:
        raise DomainError("invalid pet role_type")


def _validate_age_group(age_group: str | None) -> None:
    if age_group is None:
        return
    if age_group not in AGE_GROUP_OPTIONS:
        raise DomainError("invalid age_group")
