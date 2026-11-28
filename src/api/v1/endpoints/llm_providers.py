from typing import Any

from fastapi import APIRouter, Query

from src.api.deps import DB, ContainerDep, CurrentUser, Locale
from src.api.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from src.orchestration.llm_providers import (
    create_provider_payload,
    daily_usage_payload,
    delete_provider_use_case,
    list_providers_payload,
    test_provider_payload,
    update_provider_payload,
)
from src.schemas.llm_provider import (
    LLMProviderCreate,
    LLMProviderResponse,
    LLMProviderUpdate,
    LLMProviderUsageDailyItem,
)
from src.schemas.response import BaseResponse, PaginatedData, PaginatedResponse, PaginationDetails

router = APIRouter()


@router.get("", response_model=PaginatedResponse[LLMProviderResponse])
def get_providers(
    db: DB,
    current_user: CurrentUser,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    provider_type: str | None = None,
    enabled: bool | None = None,
) -> Any:
    result = list_providers_payload(
        db, page=page, page_size=page_size, provider_type=provider_type, enabled=enabled
    )
    if result.error_code != 0:
        return PaginatedResponse[LLMProviderResponse](
            code=result.error_code,
            message=result.error_message,
            data=PaginatedData(
                list=[],
                pagination=PaginationDetails(page=page, page_size=page_size, total=0),
            ),
        )
    return PaginatedResponse[LLMProviderResponse](
        data=PaginatedData(
            list=result.items,
            pagination=PaginationDetails(page=page, page_size=page_size, total=result.total),
        ),
    )


@router.post("", response_model=BaseResponse[LLMProviderResponse])
def create_provider(
    db: DB, current_user: CurrentUser, locale: Locale, data: LLMProviderCreate
) -> Any:
    result = create_provider_payload(db, data.model_dump(), locale)
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    return BaseResponse(data=LLMProviderResponse.model_validate(result.provider))


@router.put("/{id}", response_model=BaseResponse[LLMProviderResponse])
def update_provider(
    db: DB, current_user: CurrentUser, locale: Locale, id: int, data: LLMProviderUpdate
) -> Any:
    result = update_provider_payload(db, id, data.model_dump(exclude_unset=True), locale)
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    return BaseResponse(data=LLMProviderResponse.model_validate(result.provider))


@router.delete("/{id}", response_model=BaseResponse[dict])
def delete_provider(db: DB, current_user: CurrentUser, locale: Locale, id: int) -> Any:
    result = delete_provider_use_case(db, id, locale)
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    return BaseResponse(data={})


@router.get("/usage/daily", response_model=BaseResponse[list[LLMProviderUsageDailyItem]])
def get_provider_daily_usage(db: DB, current_user: CurrentUser, days: int = 7) -> Any:
    return BaseResponse(data=daily_usage_payload(db, days))


@router.post("/{id}/test", response_model=BaseResponse[dict])
def test_provider(
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    id: int,
    container: ContainerDep,
) -> Any:
    result = test_provider_payload(db, id, locale, container)
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)
    return BaseResponse(data=result.payload)
