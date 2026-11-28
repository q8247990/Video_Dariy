"""Daily-summary HTTP transport: DI + query-service / use-case call + envelope."""

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Query

from src.api.deps import DB, CurrentUser, Locale, Orchestrator
from src.api.error_status import BusinessCode
from src.api.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, paginate
from src.api.presenters.daily_summary import to_daily_summary_response
from src.core.i18n import t
from src.orchestration.daily_summary.use_case_generate_all import (
    generate_all_daily_summaries_use_case,
)
from src.orchestration.query.service import HomeQueryService
from src.schemas.daily_summary import DailySummaryResponse
from src.schemas.response import BaseResponse, PaginatedResponse

router = APIRouter()


@router.get("", response_model=PaginatedResponse[DailySummaryResponse])
def get_daily_summaries(
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
) -> Any:
    query = HomeQueryService(db).daily_summary_query()

    return paginate(
        query,
        page=page,
        page_size=page_size,
        schema=DailySummaryResponse,
        transform=lambda summary: to_daily_summary_response(summary, locale),
    )


@router.post("/generate-all", response_model=BaseResponse[dict])
def generate_all_daily_summaries(
    db: DB, current_user: CurrentUser, locale: Locale, orchestrator: Orchestrator
) -> Any:
    result = generate_all_daily_summaries_use_case(db, locale=locale, orchestrator=orchestrator)
    if result.error_code != 0:
        return BaseResponse(code=result.error_code, message=result.error_message)

    return BaseResponse(
        data={
            "earliest_date": result.earliest_date,
            "latest_date": result.latest_date,
            "target_dates": result.target_dates,
            "queued_count": result.queued_count,
            "skipped_count": result.skipped_count,
            "task_ids": result.task_ids,
            "skipped_dates": result.skipped_dates,
        }
    )


@router.get("/{date_str}", response_model=BaseResponse[DailySummaryResponse])
def get_daily_summary(db: DB, current_user: CurrentUser, locale: Locale, date_str: str) -> Any:
    try:
        target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return BaseResponse(
            code=BusinessCode.VALIDATION_ERROR, message=t("summary.invalid_date", locale)
        )

    summary = HomeQueryService(db).get_daily_summary_for_date(target_date)
    if summary is None:
        return BaseResponse(code=BusinessCode.NOT_FOUND, message=t("summary.not_found", locale))

    return BaseResponse(data=to_daily_summary_response(summary, locale))
