"""Domain enums and derived sets for video-pipeline state and source types."""

from enum import Enum


class SourceType(str, Enum):
    LOCAL_DIRECTORY = "local_directory"


SUPPORTED_SCAN_SOURCE_TYPES = {SourceType.LOCAL_DIRECTORY}


class ValidationStatus(str, Enum):
    SUCCESS = "success"
    FAILED = "failed"


class TaskType(str, Enum):
    SESSION_BUILD = "session_build"
    SESSION_ANALYSIS = "session_analysis"
    DAILY_SUMMARY_GENERATION = "daily_summary_generation"


class ScanMode(str, Enum):
    HOT = "hot"
    FULL = "full"


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    SKIPPED = "skipped"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


class SessionAnalysisStatus(str, Enum):
    OPEN = "open"
    SEALED = "sealed"
    ANALYZING = "analyzing"
    PARTIAL = "partial"
    SUCCESS = "success"
    FAILED = "failed"


class AnalysisPriority(str, Enum):
    HOT = "hot"
    FULL = "full"
