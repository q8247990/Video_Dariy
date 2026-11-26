import io
import logging
import os
from typing import Any, cast

from fastapi import APIRouter, Query, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from src.api.deps import DB, ContainerDep, CurrentUser, Locale
from src.api.error_status import BusinessCode
from src.api.v1.endpoints.media import capability_url, verify_media_capability
from src.core.config import settings
from src.core.i18n import t
from src.models.home_entity_profile import HomeEntityProfile
from src.models.home_profile import HomeProfile
from src.orchestration.home_profile import (
    GenerateEntityAppearanceResult,
    generate_entity_appearance_use_case,
)
from src.schemas.home_profile import (
    HomeEntityResponse,
    HomeEntityUpdate,
    HomeOptionsResponse,
    HomeProfileResponse,
    HomeProfileUpsert,
    MemberCreate,
    PetCreate,
)
from src.schemas.response import BaseResponse
from src.services.home_profile import (
    create_member,
    create_pet,
    disable_entity,
    get_entity_by_id,
    get_options,
    get_or_create_home_profile,
    list_entities,
    save_home_profile,
    update_entity,
)
from src.services.system_config_registry import (
    HOME_PROFILE_INITIALIZED,
    MEDIA_ENTITY_IMAGE_TTL_SECONDS,
    get_config,
    set_config,
)

logger = logging.getLogger(__name__)

router = APIRouter()

_ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
_MAX_IMAGE_SIZE = 10 * 1024 * 1024
_IMAGE_MAX_SIDE = 512


def _entity_image_path(entity_id: int) -> str:
    return os.path.join(settings.ENTITY_IMAGE_ROOT, f"entity_{entity_id}.jpg")


def _entity_image_ttl_seconds(db: Session) -> int:
    return int(get_config(db, MEDIA_ENTITY_IMAGE_TTL_SECONDS))


def _entity_image_url(entity_id: int, ttl_seconds: int) -> str:
    return capability_url(
        f"{settings.API_V1_STR}/home-profile/entities/{entity_id}/image",
        "image",
        entity_id,
        ttl_seconds,
    )


def _build_entity_response(entity: HomeEntityProfile, ttl_seconds: int) -> HomeEntityResponse:
    data = HomeEntityResponse.model_validate(entity)
    if entity.image_path and os.path.exists(entity.image_path):
        data.image_url = _entity_image_url(entity.id, ttl_seconds)
    return data


def _build_home_profile_response(profile: HomeProfile) -> HomeProfileResponse:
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


@router.get("", response_model=BaseResponse[HomeProfileResponse])
def get_home_profile(db: DB, current_user: CurrentUser) -> Any:
    profile = get_or_create_home_profile(db)
    db.commit()
    return BaseResponse(data=_build_home_profile_response(profile))


@router.put("", response_model=BaseResponse[HomeProfileResponse])
def put_home_profile(db: DB, current_user: CurrentUser, payload: HomeProfileUpsert) -> Any:
    profile = save_home_profile(db, payload)
    set_config(db, HOME_PROFILE_INITIALIZED, True)
    db.commit()
    db.refresh(profile)
    return BaseResponse(data=_build_home_profile_response(profile))


@router.get("/entities", response_model=BaseResponse[list[HomeEntityResponse]])
def get_home_entities(
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    entity_type: str | None = None,
    include_disabled: bool = False,
) -> Any:
    if entity_type is not None and entity_type not in {"member", "pet"}:
        return BaseResponse(
            code=BusinessCode.VALIDATION_ERROR, message=t("entity.invalid_entity_type", locale)
        )
    entities = list_entities(db, entity_type=entity_type, include_disabled=include_disabled)
    ttl_seconds = _entity_image_ttl_seconds(db)
    data = [_build_entity_response(item, ttl_seconds) for item in entities]
    return BaseResponse(data=data)


@router.post("/entities/member", response_model=BaseResponse[HomeEntityResponse])
def create_home_member(db: DB, current_user: CurrentUser, payload: MemberCreate) -> Any:
    try:
        entity = create_member(db, payload.model_dump())
        db.commit()
    except ValueError as exc:
        return BaseResponse(code=BusinessCode.CONFLICT, message=str(exc))
    return BaseResponse(data=_build_entity_response(entity, _entity_image_ttl_seconds(db)))


@router.post("/entities/pet", response_model=BaseResponse[HomeEntityResponse])
def create_home_pet(db: DB, current_user: CurrentUser, payload: PetCreate) -> Any:
    try:
        entity = create_pet(db, payload.model_dump())
        db.commit()
    except ValueError as exc:
        return BaseResponse(code=BusinessCode.CONFLICT, message=str(exc))
    return BaseResponse(data=_build_entity_response(entity, _entity_image_ttl_seconds(db)))


@router.put("/entities/{entity_id}", response_model=BaseResponse[HomeEntityResponse])
def update_home_entity(
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    entity_id: int,
    payload: HomeEntityUpdate,
) -> Any:
    try:
        entity = update_entity(db, entity_id, payload)
        db.commit()
    except ValueError as exc:
        return BaseResponse(code=BusinessCode.CONFLICT, message=str(exc))

    if entity is None:
        return BaseResponse(code=BusinessCode.NOT_FOUND, message=t("entity.not_found", locale))
    return BaseResponse(data=_build_entity_response(entity, _entity_image_ttl_seconds(db)))


@router.delete("/entities/{entity_id}", response_model=BaseResponse[dict])
def delete_home_entity(db: DB, current_user: CurrentUser, locale: Locale, entity_id: int) -> Any:
    ok = disable_entity(db, entity_id)
    db.commit()
    if not ok:
        return BaseResponse(code=BusinessCode.NOT_FOUND, message=t("entity.not_found", locale))
    return BaseResponse(data={})


@router.get("/entities/{entity_id}/image")
def get_entity_image(
    entity_id: int, db: DB, locale: Locale, token: str | None = Query(default=None)
) -> Any:
    verify_media_capability(token, "image", entity_id)
    entity = get_entity_by_id(db, entity_id)
    if entity is None:
        return BaseResponse(code=BusinessCode.NOT_FOUND, message=t("entity.not_found", locale))
    image_path = _entity_image_path(entity_id)
    if not entity.image_path or not os.path.exists(image_path):
        return BaseResponse(
            code=BusinessCode.UNPROCESSABLE_ENTITY, message=t("entity.no_image", locale)
        )
    return FileResponse(image_path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post("/entities/{entity_id}/image", response_model=BaseResponse[HomeEntityResponse])
async def upload_entity_image(
    entity_id: int, db: DB, current_user: CurrentUser, locale: Locale, file: UploadFile
) -> Any:
    from PIL import Image

    entity = get_entity_by_id(db, entity_id)
    if entity is None:
        return BaseResponse(code=BusinessCode.NOT_FOUND, message=t("entity.not_found", locale))

    if file.content_type not in _ALLOWED_IMAGE_TYPES:
        return BaseResponse(
            code=BusinessCode.VALIDATION_ERROR, message=t("entity.unsupported_image_format", locale)
        )

    raw = await file.read()
    if len(raw) > _MAX_IMAGE_SIZE:
        return BaseResponse(
            code=BusinessCode.VALIDATION_ERROR, message=t("entity.image_too_large", locale)
        )

    try:
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        w, h = img.size
        image_any = cast(Any, Image)
        resampling = (
            image_any.Resampling.LANCZOS if hasattr(Image, "Resampling") else image_any.LANCZOS
        )
        if max(w, h) > _IMAGE_MAX_SIDE:
            ratio = _IMAGE_MAX_SIDE / max(w, h)
            img = img.resize((int(w * ratio), int(h * ratio)), resampling)

        os.makedirs(settings.ENTITY_IMAGE_ROOT, exist_ok=True)
        save_path = _entity_image_path(entity_id)
        img.save(save_path, "JPEG", quality=85)
    except Exception as exc:
        logger.error("Failed to process image for entity %s: %s", entity_id, exc)
        return BaseResponse(
            code=BusinessCode.INTERNAL_ERROR, message=t("entity.image_process_failed", locale)
        )

    entity.image_path = save_path
    db.commit()
    db.refresh(entity)
    return BaseResponse(data=_build_entity_response(entity, _entity_image_ttl_seconds(db)))


@router.delete("/entities/{entity_id}/image", response_model=BaseResponse[HomeEntityResponse])
def delete_entity_image(entity_id: int, db: DB, current_user: CurrentUser, locale: Locale) -> Any:
    entity = get_entity_by_id(db, entity_id)
    if entity is None:
        return BaseResponse(code=BusinessCode.NOT_FOUND, message=t("entity.not_found", locale))

    if entity.image_path and os.path.exists(entity.image_path):
        try:
            os.remove(entity.image_path)
        except OSError as exc:
            logger.warning("Failed to delete image file for entity %s: %s", entity_id, exc)

    entity.image_path = None
    db.commit()
    db.refresh(entity)
    return BaseResponse(data=_build_entity_response(entity, _entity_image_ttl_seconds(db)))


@router.post(
    "/entities/{entity_id}/generate-appearance",
    response_model=BaseResponse[HomeEntityResponse],
)
def generate_entity_appearance(
    entity_id: int,
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    container: ContainerDep,
) -> Any:
    result: GenerateEntityAppearanceResult = generate_entity_appearance_use_case(
        db=db,
        entity_id=entity_id,
        locale=locale,
        container=container,
        entity_image_path_resolver=_entity_image_path,
        entity_response_builder=lambda entity: _build_entity_response(
            entity, _entity_image_ttl_seconds(db)
        ),
    )
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    db.commit()
    return BaseResponse(data=result.entity)


@router.get("/options", response_model=BaseResponse[HomeOptionsResponse])
def get_home_options(db: DB, current_user: CurrentUser) -> Any:
    options = get_options()
    return BaseResponse(data=HomeOptionsResponse.model_validate(options))
