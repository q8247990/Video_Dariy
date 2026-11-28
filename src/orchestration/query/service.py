"""Shared query-layer service.

Provides ``get_data_availability`` / ``search_events`` / ``get_sessions``
/ ``get_daily_summary`` for both the QA agent and MCP.
"""

import logging
from datetime import date
from typing import Any, cast

from sqlalchemy import ColumnElement, func, or_, text
from sqlalchemy.orm import Query, Session

from src.domain.limits import DEFAULT_TOOL_LIMIT, clamp_limit
from src.models.daily_summary import DailySummary
from src.models.event_record import EventRecord
from src.models.home_profile import HomeProfile
from src.models.video_session import VideoSession
from src.models.video_source import VideoSource
from src.orchestration.query.schemas import (
    DailySummaryResult,
    DataAvailability,
    DateRange,
    EventFilters,
    EventResult,
    SessionListFilters,
    SessionResult,
    TimeRange,
)
from src.schemas.home_profile import coerce_focus_points
from src.services.attention import attention_focus_keys, is_attention_event
from src.services.measures.queries import attention_condition

logger = logging.getLogger(__name__)


class HomeQueryService:
    def __init__(self, db: Session):
        self.db = db
        self._attention_cache: frozenset[str] | None = None

    def _attention_keys(self) -> frozenset[str]:
        if self._attention_cache is None:
            profile = self.db.query(HomeProfile).order_by(HomeProfile.id.asc()).first()
            self._attention_cache = (
                attention_focus_keys(coerce_focus_points(profile.focus_points_json))
                if profile is not None
                else frozenset()
            )
        return self._attention_cache

    # ------------------------------------------------------------------
    # get_data_availability
    # ------------------------------------------------------------------

    def get_data_availability(self) -> DataAvailability:
        """返回系统中数据的时间范围和视频源列表。"""
        row = self.db.query(
            func.min(EventRecord.event_start_time),
            func.max(EventRecord.event_start_time),
            func.count(EventRecord.id),
        ).one()

        earliest_dt, latest_dt, total_count = row
        earliest_date = earliest_dt.date() if earliest_dt else None
        latest_date = latest_dt.date() if latest_dt else None

        sources = self.db.query(VideoSource).all()
        source_list = [{"name": s.source_name, "enabled": s.enabled} for s in sources]

        return DataAvailability(
            earliest_event_date=earliest_date,
            latest_event_date=latest_date,
            total_event_count=total_count,
            video_sources=source_list,
        )

    # ------------------------------------------------------------------
    # search_events
    # ------------------------------------------------------------------

    def search_events(
        self,
        time_range: TimeRange,
        filters: EventFilters | None = None,
    ) -> list[EventResult]:
        """按条件查询事件列表。"""
        if filters is None:
            filters = EventFilters()

        query = (
            self.db.query(EventRecord)
            .join(VideoSession)
            .filter(
                VideoSession.analysis_status == "success",
                EventRecord.event_start_time >= time_range.start,
                EventRecord.event_start_time <= time_range.end,
            )
        )

        # 事件类型过滤
        if filters.event_types:
            query = query.filter(EventRecord.event_type.in_(filters.event_types))

        if filters.attention is not None:
            query = self._apply_attention_filter(query, filters.attention)

        # 主体过滤
        if filters.subjects:
            subject_condition = self._build_subject_filter(filters.subjects)
            if subject_condition is not None:
                query = query.filter(subject_condition)

        # 关键词过滤
        if filters.keywords:
            keyword_conditions = []
            for kw in filters.keywords:
                kw_text = kw.strip()
                if kw_text:
                    keyword_conditions.append(
                        or_(
                            EventRecord.title.ilike(f"%{kw_text}%"),
                            EventRecord.summary.ilike(f"%{kw_text}%"),
                            EventRecord.detail.ilike(f"%{kw_text}%"),
                        )
                    )
            if keyword_conditions:
                query = query.filter(or_(*keyword_conditions))

        query = query.order_by(EventRecord.event_start_time.desc())
        rows = query.limit(clamp_limit(filters.limit)).all()

        return [self._event_to_result(row) for row in rows]

    # ------------------------------------------------------------------
    # get_sessions
    # ------------------------------------------------------------------

    def get_sessions(
        self,
        time_range: TimeRange,
        subjects: list[str] | None = None,
        limit: int = DEFAULT_TOOL_LIMIT,
    ) -> list[SessionResult]:
        """按时间和主体查询 session 摘要列表。"""
        query = self.db.query(VideoSession).filter(
            VideoSession.session_start_time >= time_range.start,
            VideoSession.session_start_time <= time_range.end,
            VideoSession.analysis_status == "success",
        )

        if subjects:
            subject_conditions = []
            for name in subjects:
                subject_conditions.append(
                    text(
                        "EXISTS ("
                        "  SELECT 1 FROM jsonb_array_elements_text("
                        "    main_subjects_json::jsonb"
                        "  ) AS elem"
                        "  WHERE elem = :name"
                        ")"
                    ).bindparams(name=name)
                )
            if subject_conditions:
                query = query.filter(or_(*subject_conditions))

        query = query.order_by(VideoSession.session_start_time.desc())
        rows = query.limit(clamp_limit(limit)).all()

        return [
            SessionResult(
                id=row.id,
                session_start_time=row.session_start_time,
                session_end_time=row.session_end_time,
                summary_text=row.summary_text or "",
                activity_level=row.activity_level or "",
                main_subjects=row.main_subjects_json or [],
                has_attention_event=bool(row.has_attention_event),
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # 页面查询（与 HTTP 端点共用同一份 WHERE / 排序事实）
    # ------------------------------------------------------------------

    def session_list_query(self, filters: SessionListFilters | None = None) -> Query:
        """Session 列表查询（过滤 + 排序）；分页交给 ``api.pagination.paginate``。"""
        effective = filters or SessionListFilters()
        query = self.db.query(VideoSession)
        if effective.source_id:
            query = query.filter(VideoSession.source_id == effective.source_id)
        if effective.analysis_status:
            query = query.filter(VideoSession.analysis_status == effective.analysis_status)
        if effective.start_time:
            query = query.filter(VideoSession.session_start_time >= effective.start_time)
        if effective.end_time:
            query = query.filter(VideoSession.session_start_time <= effective.end_time)
        return query.order_by(
            VideoSession.session_start_time.desc(),
            VideoSession.updated_at.desc(),
        )

    def list_session_events(
        self,
        session_id: int,
        *,
        order: str = "asc",
    ) -> tuple[VideoSession | None, list[EventRecord]]:
        """返回 (session, 子事件)。session 不存在时第一项为 ``None``。"""
        session = self.db.query(VideoSession).filter(VideoSession.id == session_id).first()
        if session is None:
            return None, []

        query = self.db.query(EventRecord).filter(EventRecord.session_id == session_id)
        if order == "desc":
            query = query.order_by(EventRecord.event_start_time.desc())
        else:
            query = query.order_by(EventRecord.event_start_time.asc())
        return session, query.all()

    # ------------------------------------------------------------------
    # get_daily_summary
    # ------------------------------------------------------------------

    def daily_summary_query(
        self,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> Query:
        """日报查询构造器（可选日期闭区间过滤 + 按日期倒序）。

        HTTP 端点（列表 / 单日）与 MCP / QA 工具（``get_daily_summary``）
        共用这一份过滤与排序事实；分页交给 ``api.pagination.paginate``。
        """
        query = self.db.query(DailySummary)
        if start_date is not None:
            query = query.filter(DailySummary.summary_date >= start_date)
        if end_date is not None:
            query = query.filter(DailySummary.summary_date <= end_date)
        return query.order_by(DailySummary.summary_date.desc())

    def get_daily_summary_for_date(self, target_date: date) -> DailySummary | None:
        """单日日报 ORM 行（不存在返回 ``None``）。

        ``start == end`` 的闭区间等价于 ``summary_date == target_date``，
        与历史端点查询语义一致。
        """
        return self.daily_summary_query(start_date=target_date, end_date=target_date).first()

    def get_daily_summary(
        self,
        date_range: DateRange,
    ) -> list[DailySummaryResult]:
        """按日期范围查询日报。"""
        rows = self.daily_summary_query(
            start_date=date_range.start_date,
            end_date=date_range.end_date,
        ).all()

        return [
            DailySummaryResult(
                date=row.summary_date,
                summary_title=row.summary_title or "",
                overall_summary=row.overall_summary or "",
                subject_sections=row.subject_sections_json or [],
                attention_items=row.attention_items_json or [],
                event_count=row.event_count or 0,
            )
            for row in rows
        ]

    # ------------------------------------------------------------------
    # 内部方法
    # ------------------------------------------------------------------

    def _apply_attention_filter(self, query: Any, attention: bool) -> Any:
        condition = attention_condition(self.db)
        return query.filter(condition if attention else ~condition)

    def _event_to_result(self, row: EventRecord) -> EventResult:
        """将 EventRecord ORM 对象转换为 EventResult。"""
        subjects: list[str] = []
        for entity in row.related_entities_json or []:
            name = entity.get("matched_profile_name") or entity.get("display_name")
            if name:
                subjects.append(name)

        return EventResult(
            id=row.id,
            event_start_time=row.event_start_time,
            event_type=row.event_type or "",
            attention=is_attention_event(
                event_type=row.event_type,
                related_entities=row.related_entities_json,
                focus_matches=row.focus_matches_json,
                attention_keys=self._attention_keys(),
            ),
            title=row.title or "",
            summary=row.summary or "",
            subjects=subjects,
        )

    @staticmethod
    def _build_subject_filter(subjects: list[str]) -> ColumnElement[bool] | None:
        """构建 PostgreSQL JSON 主体过滤条件。"""
        conditions: list[ColumnElement[bool]] = []
        for name in subjects:
            conditions.append(
                cast(
                    ColumnElement[bool],
                    text(
                        "EXISTS ("
                        "  SELECT 1 FROM jsonb_array_elements("
                        "    related_entities_json::jsonb"
                        "  ) AS elem"
                        "  WHERE ("
                        "    elem->>'matched_profile_name' = :name"
                        "    OR elem->>'display_name' = :name"
                        "  )"
                        "  AND elem->>'recognition_status' IN ('confirmed', 'suspected')"
                        ")"
                    ).bindparams(name=name),
                )
            )

        if not conditions:
            return None
        if len(conditions) == 1:
            return conditions[0]
        return or_(*conditions)
