from typing import Any

from fastapi import APIRouter, Query

from src.api.deps import DB, ContainerDep, CurrentUser, Locale
from src.api.pagination import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, paginate
from src.orchestration.qa.history_query import chat_history_query
from src.orchestration.qa.schemas import project_event_references
from src.orchestration.qa.use_case_ask import ask_home_question
from src.schemas.chat import ChatAskRequest, ChatAskResponse, ChatQueryResponse
from src.schemas.response import BaseResponse, PaginatedResponse

router = APIRouter()


@router.post("/ask", response_model=BaseResponse[ChatAskResponse])
def ask_question(
    db: DB,
    current_user: CurrentUser,
    locale: Locale,
    container: ContainerDep,
    request: ChatAskRequest,
) -> Any:
    result = ask_home_question(
        db,
        llm_factory=container.llm_factory,
        question=request.question,
        locale=locale,
    )
    if result.code != 0:
        return BaseResponse(code=result.code, message=result.message)

    return BaseResponse(
        data=ChatAskResponse(
            question=result.question,
            answer_text=result.answer_text,
            referenced_events=project_event_references(result.referenced_events),
            referenced_sessions=[{"id": item.id} for item in result.referenced_sessions],
        )
    )


@router.get("/history", response_model=PaginatedResponse[ChatQueryResponse])
def get_chat_history(
    db: DB,
    current_user: CurrentUser,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
) -> Any:
    query = chat_history_query(db)
    return paginate(query, page, page_size, ChatQueryResponse)
