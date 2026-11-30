"""PostgreSQL 集成冒烟测试：验证 conftest 的 PG 夹具与整改前种子快照。

运行方式::

    DATABASE_URL=postgresql+psycopg://user:pass@host:5432/db pytest -m postgres

未设置 DATABASE_URL 时，显式选择 ``-m postgres`` 会以明确的 setup 失败结束；
默认运行中这些测试会被显式跳过（见 tests/conftest.py）。
"""

from datetime import timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from scripts.pre_remediation_seed import (
    ANCHOR_SESSION_START,
    EXPECTED_ROW_COUNTS,
    seed_pre_remediation,
    verify_pre_remediation,
)

pytestmark = pytest.mark.postgres


def test_pre_remediation_seed_restore_and_verify(
    postgres_migrated_engine: Engine, postgres_schema: str
) -> None:
    with postgres_migrated_engine.connect() as conn:
        with Session(bind=conn) as session:
            existing_session_count = session.execute(
                text("SELECT count(*) FROM video_session")
            ).scalar_one()
            session.execute(text("TRUNCATE TABLE video_source, task_run, daily_summary CASCADE"))
            seed_pre_remediation(session)
            actual = verify_pre_remediation(session)
            assert actual == EXPECTED_ROW_COUNTS

            # 0014 迁移后为 timestamptz；naive 锚点按上海墙钟时间解释，再比较 UTC 瞬时值。
            row = conn.execute(
                text("SELECT session_start_time FROM video_session WHERE id = 1")
            ).scalar_one()
            expected_utc = ANCHOR_SESSION_START.replace(
                tzinfo=ZoneInfo("Asia/Shanghai")
            ).astimezone(timezone.utc)
            assert row.astimezone(timezone.utc) == expected_utc
            assert row.tzinfo is not None

            session.rollback()
        # 显式回滚后库内无残留，保证测试之间无共享状态
        with Session(bind=conn) as check_session:
            remaining = check_session.execute(
                text("SELECT count(*) FROM video_session")
            ).scalar_one()
            assert remaining == existing_session_count
