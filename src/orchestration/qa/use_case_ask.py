"""Chat ``/ask`` orchestration: QA request assembly and business-code mapping.

The web endpoint used to build the :class:`QARequest` (home timezone, UTC
"now", ``write_query_log=True`` / ``request_source="web"``) and translate the
raised exceptions into business codes inline. The history write already lives
in :class:`~src.orchestration.qa.agent_strategy.AgentQAStrategy`; everything
else about answering a web question is gathered here so the endpoint only maps
an :class:`AskResult` onto the ``BaseResponse`` envelope.

The exception → code mapping must keep its historical order:
``QAProviderNotConfiguredError`` subclasses ``ValueError``, so catching it
before the generic ``ValueError`` branch is load-bearing (no-provider stays
``5000``, an empty question stays ``4000``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Final, Sequence

from sqlalchemy.orm import Session

from src.core.i18n import t
from src.orchestration.qa.errors import QAProviderInvokeError, QAProviderNotConfiguredError
from src.orchestration.qa.schemas import (
    EventEvidence,
    QARequest,
    SessionEvidence,
)
from src.orchestration.qa.service import QAService
from src.ports.llm_gateway import LLMGatewayFactoryPort
from src.services.home_timezone import get_home_timezone

#: Business codes mirrored as literals (the transport ``BusinessCode`` enum
#: must not be imported from orchestration). Same values, same meanings:
#: ``VALIDATION_ERROR`` / ``UNAVAILABLE`` / ``INTERNAL_ERROR``.
OK: Final = 0
VALIDATION_ERROR: Final = 4000
UNAVAILABLE: Final = 5002
INTERNAL_ERROR: Final = 5000


@dataclass(frozen=True)
class AskResult:
    """Outcome of one web ask.

    On success ``code`` is ``0`` and the answer fields carry the
    :class:`~src.orchestration.qa.schemas.QAResult` projection inputs.
    On failure ``code`` is the business code and ``message`` the
    (possibly localized) text the endpoint puts in the envelope.
    """

    code: int
    message: str = ""
    question: str = ""
    answer_text: str = ""
    referenced_events: Sequence[EventEvidence] = ()
    referenced_sessions: Sequence[SessionEvidence] = ()


def ask_home_question(
    db: Session,
    *,
    llm_factory: LLMGatewayFactoryPort,
    question: str,
    locale: str,
) -> AskResult:
    """Answer ``question`` through the agentic QA pipeline (writes the history row).

    Preserved semantics from the legacy endpoint:

    * ``now`` is captured UTC, the timezone key comes from the configured
      ``home_timezone`` system config;
    * ``write_query_log=True`` / ``request_source="web"``;
    * no QA provider → ``5000`` + ``chat.no_qa_provider`` (localized);
    * provider/agent invocation failure → ``5002`` + ``str(error)``;
    * empty/blank question (``DomainError``) or any other ``ValueError``
      → ``4000`` + ``str(error)``.
    """

    try:
        service = QAService(db, llm_factory=llm_factory)
        result = service.answer(
            QARequest(
                question=question,
                now=datetime.now(timezone.utc),
                timezone=get_home_timezone(db).key,
                write_query_log=True,
                request_source="web",
                locale=locale,
            )
        )
    except QAProviderNotConfiguredError:
        return AskResult(code=INTERNAL_ERROR, message=t("chat.no_qa_provider", locale))
    except QAProviderInvokeError as error:
        return AskResult(code=UNAVAILABLE, message=str(error))
    except ValueError as error:
        return AskResult(code=VALIDATION_ERROR, message=str(error))

    return AskResult(
        code=OK,
        question=result.question,
        answer_text=result.answer_text,
        referenced_events=result.referenced_events,
        referenced_sessions=result.referenced_sessions,
    )


__all__ = ["AskResult", "ask_home_question"]
