"""Daily-summary trigger use case for ``POST /tasks/summarize``.

The trigger has no preconditions of its own (the summarizer orchestration
decides what to generate); what belongs to orchestration is the command
construction plus the commit + delivery-flush ordering, which the endpoint
used to hand-roll.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from src.contracts.commands import GenerateDailySummaryCommand
from src.domain.enums import TaskType
from src.orchestration.tasks.use_case_dispatch import (
    TaskDispatchResult,
    run_dispatch_with_delivery,
)
from src.ports.task_dispatcher import TaskDispatcherPort


def trigger_summarize_use_case(
    db: Session,
    *,
    target_date: str | None,
    locale: str,
    orchestrator: TaskDispatcherPort,
) -> TaskDispatchResult:
    """Dispatch daily summary generation for ``target_date`` (``None`` = yesterday).

    Broker unavailable → ``5001`` (``task.queue_unavailable``), with the
    business write rolled back by the delivery flow.
    """

    def _dispatch() -> str | None:
        return orchestrator.dispatch_generate_daily_summary(
            db,
            GenerateDailySummaryCommand(target_date_str=target_date),
        )

    return run_dispatch_with_delivery(
        db,
        locale=locale,
        task_type=TaskType.DAILY_SUMMARY_GENERATION,
        target=target_date,
        dispatch=_dispatch,
    )


__all__ = ["trigger_summarize_use_case"]
