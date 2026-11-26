"""Domain-level structural view of a daily-summary attempt row.

The attempt-repository port must not import ``src.models`` (ports may
depend only on ports, contracts and domain). Consumers of the port only
read a handful of scalar fields off the returned row (``id``,
``attempt_no``, ``status``), so the port expresses the row as this
minimal :class:`AttemptRecord` Protocol and the concrete ORM entity in
:mod:`src.models.daily_summary_attempt` satisfies it structurally.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class AttemptRecord(Protocol):
    """Read-only scalar view of one attempt row."""

    @property
    def id(self) -> int: ...

    @property
    def attempt_no(self) -> int: ...

    @property
    def status(self) -> str: ...


@dataclass(frozen=True)
class ClaimedAttempt:
    """Result of claiming the per-date active attempt slot."""

    attempt: AttemptRecord
    created: bool


__all__ = ["AttemptRecord", "ClaimedAttempt"]
