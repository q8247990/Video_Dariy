"""HTTP contract tests for the session / event read endpoints.

Safety net for the MCP/QA core-consolidation refactor: these lock the
wire contract of

* ``GET /api/v1/sessions`` (pagination envelope + filters + sort),
* ``GET /api/v1/sessions/{id}/events`` (ordering + not-found code),
* ``GET /api/v1/events/{id}`` (detail projection incl. source + tags),

which the refactor must keep byte-identical (no HTTP response shape or
pagination envelope changes allowed). Pattern follows
``tests/integration/test_daily_summaries_http.py`` (make_http_client + pg_db).
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from src.api.v1.endpoints import events as events_module
from src.api.v1.endpoints import sessions as sessions_module
from src.core.pipeline_constants import SessionAnalysisStatus
from src.models.event_record import EventRecord
from src.models.event_tag_rel import EventTagRel
from src.models.tag_definition import TagDefinition
from src.models.video_session import VideoSession
from src.models.video_source import VideoSource

pytestmark = pytest.mark.postgres


@pytest.fixture
def client(pg_db: Session, make_http_client) -> TestClient:
    with make_http_client(
        [
            (sessions_module.router, "/api/v1/sessions"),
            (events_module.router, "/api/v1/events"),
        ]
    ) as test_client:
        yield test_client


def _seed_source(db: Session, name: str) -> VideoSource:
    source = VideoSource(
        source_name=name,
        camera_name=f"cam-{name}",
        location_name="门口",
        source_type="local_directory",
        enabled=True,
    )
    db.add(source)
    db.flush()
    return source


def _seed_session(
    db: Session,
    source: VideoSource,
    *,
    start: datetime,
    analysis_status: str = SessionAnalysisStatus.SUCCESS,
) -> VideoSession:
    session = VideoSession(
        source_id=source.id,
        session_start_time=start,
        session_end_time=start + timedelta(minutes=10),
        total_duration_seconds=600,
        analysis_status=analysis_status,
    )
    db.add(session)
    db.flush()
    return session


def _seed_event(
    db: Session,
    source: VideoSource,
    session: VideoSession,
    *,
    start: datetime,
    title: str = "门口停留",
) -> EventRecord:
    event = EventRecord(
        source_id=source.id,
        session_id=session.id,
        event_start_time=start,
        event_end_time=start + timedelta(minutes=2),
        object_type="human",
        action_type="stay",
        event_type="abnormal_stay",
        title=title,
        summary="一名人员在门口短暂停留。",
        description="一名人员在门口短暂停留。",
    )
    db.add(event)
    db.flush()
    return event


# ---------------------------------------------------------------------------
# GET /api/v1/sessions
# ---------------------------------------------------------------------------


def test_sessions_list_pagination_envelope_and_desc_order(
    client: TestClient, pg_db: Session
) -> None:
    source = _seed_source(pg_db, "src-list")
    first = _seed_session(pg_db, source, start=datetime(2026, 3, 10, 8, 0, 0))
    second = _seed_session(pg_db, source, start=datetime(2026, 3, 11, 8, 0, 0))
    third = _seed_session(pg_db, source, start=datetime(2026, 3, 12, 8, 0, 0))
    pg_db.commit()

    response = client.get("/api/v1/sessions?page=1&page_size=2")

    assert response.status_code == 200
    payload = response.json()
    assert payload["code"] == 0
    data = payload["data"]
    # newest-first sort by session_start_time
    assert [item["id"] for item in data["list"]] == [third.id, second.id]
    assert data["pagination"] == {"page": 1, "page_size": 2, "total": 3}

    page2 = client.get("/api/v1/sessions?page=2&page_size=2").json()
    assert [item["id"] for item in page2["data"]["list"]] == [first.id]
    assert page2["data"]["pagination"]["total"] == 3


def test_sessions_list_filters_by_source_status_and_time(
    client: TestClient, pg_db: Session
) -> None:
    source_a = _seed_source(pg_db, "src-a")
    source_b = _seed_source(pg_db, "src-b")
    target = _seed_session(pg_db, source_a, start=datetime(2026, 3, 10, 8, 0, 0))
    other_source = _seed_session(pg_db, source_b, start=datetime(2026, 3, 10, 9, 0, 0))
    _seed_session(
        pg_db,
        source_a,
        start=datetime(2026, 3, 11, 9, 0, 0),
        analysis_status=SessionAnalysisStatus.FAILED,
    )
    _seed_session(pg_db, source_a, start=datetime(2026, 3, 12, 9, 0, 0))
    pg_db.commit()

    by_source = client.get(f"/api/v1/sessions?source_id={source_a.id}").json()
    assert by_source["data"]["pagination"]["total"] == 3

    by_status = client.get("/api/v1/sessions?analysis_status=failed").json()
    assert by_status["data"]["pagination"]["total"] == 1

    by_range = client.get(
        "/api/v1/sessions",
        params={
            "start_time": "2026-03-10T00:00:00",
            "end_time": "2026-03-10T23:59:59",
        },
    ).json()
    assert by_range["data"]["pagination"]["total"] == 2
    assert {item["id"] for item in by_range["data"]["list"]} == {target.id, other_source.id}

    combined = client.get(
        "/api/v1/sessions",
        params={
            "source_id": source_a.id,
            "analysis_status": "success",
            "start_time": "2026-03-10T00:00:00",
            "end_time": "2026-03-10T23:59:59",
        },
    ).json()
    assert [item["id"] for item in combined["data"]["list"]] == [target.id]


# ---------------------------------------------------------------------------
# GET /api/v1/sessions/{id}/events
# ---------------------------------------------------------------------------


def test_session_events_ordered_asc_and_desc(client: TestClient, pg_db: Session) -> None:
    source = _seed_source(pg_db, "src-events")
    session = _seed_session(pg_db, source, start=datetime(2026, 3, 10, 8, 0, 0))
    early = _seed_event(pg_db, source, session, start=datetime(2026, 3, 10, 8, 1, 0), title="早")
    late = _seed_event(pg_db, source, session, start=datetime(2026, 3, 10, 8, 5, 0), title="晚")
    pg_db.commit()

    asc = client.get(f"/api/v1/sessions/{session.id}/events?order=asc").json()
    assert asc["code"] == 0
    assert [item["id"] for item in asc["data"]] == [early.id, late.id]
    # child-event rows carry the session projection fields
    assert asc["data"][0]["session_analysis_status"] == SessionAnalysisStatus.SUCCESS
    assert asc["data"][0]["session_total_duration_seconds"] == 600

    desc = client.get(f"/api/v1/sessions/{session.id}/events?order=desc").json()
    assert [item["id"] for item in desc["data"]] == [late.id, early.id]


def test_session_events_returns_4002_when_session_missing(
    client: TestClient, pg_db: Session
) -> None:
    payload = client.get("/api/v1/sessions/999999/events").json()
    assert payload["code"] == 4002
    assert payload["data"] is None


# ---------------------------------------------------------------------------
# GET /api/v1/events/{id}
# ---------------------------------------------------------------------------


def test_event_detail_projection_with_source_and_tags(client: TestClient, pg_db: Session) -> None:
    source = _seed_source(pg_db, "src-detail")
    session = _seed_session(pg_db, source, start=datetime(2026, 3, 10, 8, 0, 0))
    event = _seed_event(pg_db, source, session, start=datetime(2026, 3, 10, 8, 2, 0))
    tag = TagDefinition(tag_name="门口停留", tag_type="custom", enabled=True)
    pg_db.add(tag)
    pg_db.flush()
    pg_db.add(EventTagRel(event_id=event.id, tag_id=tag.id))
    pg_db.commit()

    response = client.get(f"/api/v1/events/{event.id}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["code"] == 0
    data = payload["data"]
    assert data["id"] == event.id
    assert data["source_name"] == "src-detail"
    assert data["camera_name"] == "cam-src-detail"
    assert data["location_name"] == "门口"
    assert data["session_analysis_status"] == SessionAnalysisStatus.SUCCESS
    assert data["session_total_duration_seconds"] == 600
    assert [t["tag_name"] for t in data["tags"]] == ["门口停留"]


def test_event_detail_returns_4002_when_missing(client: TestClient, pg_db: Session) -> None:
    payload = client.get("/api/v1/events/999999").json()
    assert payload["code"] == 4002
    assert payload["data"] is None


def test_event_detail_payload_field_set(client: TestClient, pg_db: Session) -> None:
    source = _seed_source(pg_db, "src-fieldset")
    session = _seed_session(pg_db, source, start=datetime(2026, 3, 10, 8, 0, 0))
    _seed_event(pg_db, source, session, start=datetime(2026, 3, 10, 8, 2, 0))
    pg_db.commit()

    events_list = client.get(f"/api/v1/sessions/{session.id}/events").json()["data"]
    assert len(events_list) == 1
    event_id = events_list[0]["id"]

    response = client.get(f"/api/v1/events/{event_id}")
    assert response.status_code == 200
    detail = response.json()["data"]

    assert set(detail.keys()) == {
        # EventRecord columns
        "id",
        "source_id",
        "session_id",
        "event_start_time",
        "event_end_time",
        "object_type",
        "action_type",
        "description",
        "confidence_score",
        "event_type",
        "title",
        "summary",
        "detail",
        "offset_start_sec",
        "offset_end_sec",
        "related_entities_json",
        "observed_actions_json",
        "interpreted_state_json",
        "focus_matches_json",
        "raw_result",
        "created_at",
        "updated_at",
        # session projection
        "session_start_time",
        "session_total_duration_seconds",
        "session_analysis_status",
        # source projection
        "source_name",
        "camera_name",
        "location_name",
        # tags
        "tags",
    }
    assert detail["source_name"] == "src-fieldset"
    assert detail["session_analysis_status"] == SessionAnalysisStatus.SUCCESS


def test_event_detail_tags_payload_field_set_and_id_ordering(
    client: TestClient, pg_db: Session
) -> None:
    source = _seed_source(pg_db, "src-tags")
    session = _seed_session(pg_db, source, start=datetime(2026, 3, 10, 8, 0, 0))
    event = _seed_event(pg_db, source, session, start=datetime(2026, 3, 10, 8, 2, 0))
    first_tag = TagDefinition(
        tag_name="门口停留", tag_type="custom", description="人员停留", enabled=True
    )
    second_tag = TagDefinition(tag_name="白天", tag_type="builtin", enabled=True)
    pg_db.add_all([first_tag, second_tag])
    pg_db.flush()
    pg_db.add_all(
        [
            EventTagRel(event_id=event.id, tag_id=first_tag.id),
            EventTagRel(event_id=event.id, tag_id=second_tag.id),
        ]
    )
    pg_db.commit()

    response = client.get(f"/api/v1/events/{event.id}")

    assert response.status_code == 200
    tags = response.json()["data"]["tags"]
    assert [t["id"] for t in tags] == [first_tag.id, second_tag.id]
    for tag in tags:
        assert set(tag.keys()) == {"id", "tag_name", "tag_type", "description", "enabled"}
    assert tags[0] == {
        "id": first_tag.id,
        "tag_name": "门口停留",
        "tag_type": "custom",
        "description": "人员停留",
        "enabled": True,
    }
    assert tags[1]["tag_type"] == "builtin"
    assert tags[1]["description"] is None


def test_session_events_list_item_field_set(client: TestClient, pg_db: Session) -> None:
    source = _seed_source(pg_db, "src-list-fields")
    session = _seed_session(pg_db, source, start=datetime(2026, 3, 10, 8, 0, 0))
    _seed_event(pg_db, source, session, start=datetime(2026, 3, 10, 8, 1, 0))
    pg_db.commit()

    response = client.get(f"/api/v1/sessions/{session.id}/events")

    assert response.status_code == 200
    items = response.json()["data"]
    assert len(items) == 1
    assert set(items[0].keys()) == {
        "id",
        "source_id",
        "session_id",
        "event_start_time",
        "event_end_time",
        "object_type",
        "action_type",
        "description",
        "confidence_score",
        "event_type",
        "title",
        "summary",
        "detail",
        "offset_start_sec",
        "offset_end_sec",
        "related_entities_json",
        "observed_actions_json",
        "interpreted_state_json",
        "focus_matches_json",
        "raw_result",
        "created_at",
        "updated_at",
        "session_start_time",
        "session_total_duration_seconds",
        "session_analysis_status",
        "tags",
    }
