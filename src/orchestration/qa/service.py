import logging

from sqlalchemy.orm import Session

from src.domain.errors import DomainError
from src.orchestration.qa.agent_strategy import AgentQAStrategy
from src.orchestration.qa.schemas import QARequest, QAResult
from src.ports.llm_gateway import LLMGatewayFactoryPort
from src.services.provider_runtime import ProviderPurpose, open_runtime

logger = logging.getLogger(__name__)

__all__ = ["QAService"]


class QAService:
    def __init__(
        self,
        db: Session,
        *,
        llm_factory: LLMGatewayFactoryPort,
    ):
        self.db = db
        self._gateway_factory = llm_factory

    def answer(self, request: QARequest) -> QAResult:
        question = request.question.strip()
        if not question:
            raise DomainError("question is required")

        gateway, provider = open_runtime(
            self.db,
            ProviderPurpose.QA,
            llm_factory=self._gateway_factory,
        )
        try:
            return AgentQAStrategy(self.db, gateway, provider).execute(question, request)
        finally:
            gateway.close()
