from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Query

from src.api.common import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, paginate
from src.api.deps import DB, ContainerDep, CurrentUser, Locale
from src.api.error_status import BusinessCode
from src.core.i18n import t
from src.models.chat_query_log import ChatQueryLog
from src.orchestration.qa.errors import QAProviderInvokeError, QAProviderNotConfiguredError
from src.orchestration.qa.schemas import QARequest, project_event_references
from src.orchestration.qa.service import QAService
from src.schemas.chat import ChatAskRequest, ChatAskResponse, ChatQueryLogResponse
from src.schemas.response import BaseResponse, PaginatedResponse
from src.services.home_timezone import get_home_timezone

router = APIRouter()


@router.post("/ask", response_model=BaseResponse[ChatAskResponse])
def ask_question(
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    container: ContainerDep,
    request: ChatAskRequest,
) -> Any:
    try:
        service = QAService(db, llm_factory=container.llm_factory)
        result = service.answer(
            QARequest(
                question=request.question,
                now=datetime.now(timezone.utc),
                timezone=get_home_timezone(db).key,
                write_query_log=True,
                request_source="web",
                locale=locale,
            )
        )
    except QAProviderNotConfiguredError:
        return BaseResponse(
            code=BusinessCode.INTERNAL_ERROR, message=t("chat.no_qa_provider", locale)
        )
    except QAProviderInvokeError as e:
        return BaseResponse(code=BusinessCode.UNAVAILABLE, message=str(e))
    except ValueError as e:
        return BaseResponse(code=BusinessCode.VALIDATION_ERROR, message=str(e))

    return BaseResponse(
        data=ChatAskResponse(
            question=result.question,
            answer_text=result.answer_text,
            referenced_events=project_event_references(result.referenced_events),
            referenced_sessions=[{"id": item.id} for item in result.referenced_sessions],
        )
    )


@router.get("/history", response_model=PaginatedResponse[ChatQueryLogResponse])
def get_chat_history(
    db: DB,
    current_user: CurrentUser,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
) -> Any:
    query = db.query(ChatQueryLog).order_by(ChatQueryLog.created_at.desc())
    return paginate(query, page, page_size, ChatQueryLogResponse)
