from dataclasses import dataclass


@dataclass(frozen=True)
class SessionBuildCommand:
    source_id: int
    scan_mode: str = "hot"  # "hot" | "full"


@dataclass(frozen=True)
class AnalyzeSessionCommand:
    session_id: int
    priority: str = "hot"  # "hot" | "full"
    recovery_attempt: int = 0


@dataclass(frozen=True)
class GenerateDailySummaryCommand:
    target_date_str: str | None = None
