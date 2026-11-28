from functools import partial
from typing import Any

from fastapi import APIRouter, Query, UploadFile
from fastapi.responses import FileResponse

from src.api.deps import DB, ContainerDep, CurrentUser, Locale
from src.api.error_status import BusinessCode
from src.api.media_capability import verify_media_capability
from src.core.i18n import t
from src.orchestration.home_profile import generate_entity_appearance_use_case
from src.schemas.home_profile import (
    ENTITY_TYPE_OPTIONS,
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
    build_entity_response,
    create_member_payload,
    create_pet_payload,
    disable_entity_payload,
    entity_image_path,
    entity_image_ttl_seconds,
    get_options,
    get_profile_payload,
    list_entity_payloads,
    put_profile_payload,
    remove_entity_image_file,
    resolve_entity_image_file,
    store_entity_image,
    update_entity_payload,
)

router = APIRouter()


@router.get("", response_model=BaseResponse[HomeProfileResponse])
def get_home_profile(db: DB, current_user: CurrentUser) -> Any:
    return BaseResponse(data=get_profile_payload(db))


@router.put("", response_model=BaseResponse[HomeProfileResponse])
def put_home_profile(db: DB, current_user: CurrentUser, payload: HomeProfileUpsert) -> Any:
    return BaseResponse(data=put_profile_payload(db, payload))


@router.get("/entities", response_model=BaseResponse[list[HomeEntityResponse]])
def get_home_entities(
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    entity_type: str | None = None,
    include_disabled: bool = False,
) -> Any:
    if entity_type is not None and entity_type not in ENTITY_TYPE_OPTIONS:
        return BaseResponse(
            code=BusinessCode.VALIDATION_ERROR, message=t("entity.invalid_entity_type", locale)
        )
    return BaseResponse(
        data=list_entity_payloads(db, entity_type=entity_type, include_disabled=include_disabled)
    )


@router.post("/entities/member", response_model=BaseResponse[HomeEntityResponse])
def create_home_member(db: DB, current_user: CurrentUser, payload: MemberCreate) -> Any:
    try:
        entity = create_member_payload(db, payload.model_dump())
    except ValueError as exc:
        return BaseResponse(code=BusinessCode.CONFLICT, message=str(exc))
    return BaseResponse(data=entity)


@router.post("/entities/pet", response_model=BaseResponse[HomeEntityResponse])
def create_home_pet(db: DB, current_user: CurrentUser, payload: PetCreate) -> Any:
    try:
        entity = create_pet_payload(db, payload.model_dump())
    except ValueError as exc:
        return BaseResponse(code=BusinessCode.CONFLICT, message=str(exc))
    return BaseResponse(data=entity)


@router.put("/entities/{entity_id}", response_model=BaseResponse[HomeEntityResponse])
def update_home_entity(
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    entity_id: int,
    payload: HomeEntityUpdate,
) -> Any:
    try:
        result = update_entity_payload(db, entity_id, payload, locale)
    except ValueError as exc:
        return BaseResponse(code=BusinessCode.CONFLICT, message=str(exc))
    if result.code != 0:
        return BaseResponse(code=result.code, message=result.message)
    return BaseResponse(data=result.entity)


@router.delete("/entities/{entity_id}", response_model=BaseResponse[dict])
def delete_home_entity(db: DB, current_user: CurrentUser, locale: Locale, entity_id: int) -> Any:
    result = disable_entity_payload(db, entity_id, locale)
    if result.code != 0:
        return BaseResponse(code=result.code, message=result.message)
    return BaseResponse(data={})


@router.get("/entities/{entity_id}/image")
def get_entity_image(
    entity_id: int, db: DB, locale: Locale, token: str | None = Query(default=None)
) -> Any:
    verify_media_capability(token, "image", entity_id)
    result = resolve_entity_image_file(db, entity_id, locale)
    if result.code != 0:
        return BaseResponse(code=result.code, message=result.message)
    assert result.path is not None
    return FileResponse(result.path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post("/entities/{entity_id}/image", response_model=BaseResponse[HomeEntityResponse])
async def upload_entity_image(
    entity_id: int, db: DB, current_user: CurrentUser, locale: Locale, file: UploadFile
) -> Any:
    raw = await file.read()
    result = store_entity_image(
        db, entity_id, content_type=file.content_type, raw=raw, locale=locale
    )
    if result.code != 0:
        return BaseResponse(code=result.code, message=result.message)
    return BaseResponse(data=result.entity)


@router.delete("/entities/{entity_id}/image", response_model=BaseResponse[HomeEntityResponse])
def delete_entity_image(entity_id: int, db: DB, current_user: CurrentUser, locale: Locale) -> Any:
    result = remove_entity_image_file(db, entity_id, locale)
    if result.code != 0:
        return BaseResponse(code=result.code, message=result.message)
    return BaseResponse(data=result.entity)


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
    result = generate_entity_appearance_use_case(
        db=db,
        entity_id=entity_id,
        locale=locale,
        container=container,
        entity_image_path_resolver=entity_image_path,
        entity_response_builder=partial(
            build_entity_response, ttl_seconds=entity_image_ttl_seconds(db)
        ),
    )
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    return BaseResponse(data=result.entity)


@router.get("/options", response_model=BaseResponse[HomeOptionsResponse])
def get_home_options(db: DB, current_user: CurrentUser) -> Any:
    options = get_options()
    return BaseResponse(data=HomeOptionsResponse.model_validate(options))
