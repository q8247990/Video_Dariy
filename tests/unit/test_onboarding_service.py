from sqlalchemy.orm import Session

from src.models.llm_provider import LLMProvider
from src.models.video_source import VideoSource
from src.services.onboarding import get_onboarding_status


def test_onboarding_status_basic_ready(pg_db: Session) -> None:
    pg_db.add(
        VideoSource(
            source_name="客厅",
            camera_name="cam-1",
            location_name="客厅",
            source_type="local_directory",
            config_json={"root_path": "/data/videos"},
            enabled=True,
            last_validate_status="success",
        )
    )
    pg_db.add(
        LLMProvider(
            provider_name="默认 Provider",
            provider_type="qa_provider",
            api_base_url="https://example.com/v1",
            api_key="x",
            model_name="test-model",
            enabled=True,
            supports_vision=True,
            supports_qa=True,
            is_default_vision=True,
            is_default_qa=True,
            last_test_status="success",
        )
    )
    pg_db.commit()

    status = get_onboarding_status(pg_db)
    assert status["overall_status"] == "basic_ready"
    assert status["basic_ready"] is True
    assert status["full_ready"] is False
