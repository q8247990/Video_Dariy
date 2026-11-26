"""Cross-family prompt snapshots for the package-move / prompt-consolidation waves."""

from __future__ import annotations

from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sqlalchemy.orm import Session

from src.models.home_entity_profile import HomeEntityProfile
from src.models.llm_provider import LLMProvider
from src.orchestration.home_profile.use_case_vision import generate_entity_appearance_use_case
from src.services.prompt_builder.v2.daily_summary import build_daily_summary_prompt
from src.services.prompt_builder.v2.qa_agent import build_qa_agent_prompt
from src.services.prompt_builder.v2.video_recognition import build_video_recognition_prompt

ANALYZER_SYSTEM_SHA256 = "e202fdb923fc22bc2bca7768cc7786328d085be5d5b47db2f54fd0b5a86fc44a"
ANALYZER_USER_SHA256 = "730c38a81d4b4b223263965be080d7eb0050e8e0f41c77ea4776d29c210b3b51"
QA_SYSTEM_SHA256 = "f2cb6a7a2be4a43e96872c29b06fe483d04e23beebd581a439d1b10a4a63a091"
DAILY_SYSTEM_SHA256 = "0a035f57904b7d1e49086c5da064675546e2874e83eb6d7776b1cb57a76285d0"
DAILY_USER_SHA256 = "4ed95c0b2ffa4e5e397ff3aad6ac5b9e3ba2b5e7fe5f502ab37e9aef00160892"


def _digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _home_context() -> dict[str, Any]:
    return {
        "home_profile": {
            "home_name": "快照之家",
            "family_tags": ["has_pet"],
            "focus_points": ["pet_status"],
            "system_style": "family_companion",
            "style_preference_text": "简洁",
            "assistant_name": "小卫",
            "home_note": "夜间安静",
        },
        "members": [
            {
                "name": "爸爸",
                "role_type": "father",
                "age_group": "adult",
                "appearance_desc": "短发",
                "note": "戴眼镜",
            }
        ],
        "pets": [
            {
                "name": "豆豆",
                "role_type": "cat",
                "breed": "橘猫",
                "appearance_desc": "橘色短毛",
                "note": "胆小",
            }
        ],
    }


def _render_analyzer() -> tuple[str, str]:
    return build_video_recognition_prompt(
        {
            "home_context": _home_context(),
            "video_source": {
                "source_name": "米家NAS",
                "camera_name": "客厅摄像头",
                "location_name": "客厅",
                "prompt_text": "电视屏幕会反光",
                "source_type": "local_directory",
            },
            "session_context": {
                "session_id": 701,
                "source_id": 70,
                "session_start_time": datetime(2026, 11, 25, 10, 0, 0),
                "session_end_time": datetime(2026, 11, 25, 10, 1, 0),
                "total_duration_seconds": 60,
                "segment_index": 0,
                "segment_start_offset_sec": 0,
                "segment_duration_seconds": 60,
            },
            "strategy_context": {
                "ingest_type": "xiaomi_nas_backup",
                "source_type": "local_directory",
                "strategy_note": "优先归纳真实变化",
            },
            "event_type_list": ["member_appear", "pet_activity"],
            "input_mode": "video",
            "frame_timestamps": [],
            "previous_subjects": ["爸爸"],
        }
    )


def _render_qa() -> str:
    return build_qa_agent_prompt(
        now_iso="2026-11-26T08:00:00+08:00",
        timezone="Asia/Shanghai",
        home_context=_home_context(),
        data_availability={
            "earliest_event_date": "2026-11-01",
            "latest_event_date": "2026-11-25",
            "total_event_count": 7,
        },
        locale="en-US",
    )


def _render_daily() -> tuple[str, str]:
    return build_daily_summary_prompt(
        {
            "home_context": _home_context(),
            "summary_date": date(2026, 11, 25),
            "time_range": {
                "start": "2026-11-25 00:00 ~ 2026-11-26 00:00（Asia/Shanghai）",
                "end": "",
            },
            "subject_sections": [
                {
                    "subject_name": "豆豆",
                    "subject_type": "pet",
                    "related_event_count": 1,
                    "related_event_summaries": [
                        {
                            "event_id": 11,
                            "event_type": "pet_activity",
                            "title": "豆豆在客厅走动",
                            "summary": "豆豆从沙发走到窗边。",
                            "recognition_status": "confirmed",
                        }
                    ],
                }
            ],
            "missing_subjects": ["爸爸"],
            "attention_candidates": [
                {
                    "event_id": 12,
                    "event_type": "scene_attention_needed",
                    "title": "镜头短暂遮挡",
                    "summary": "画面右侧出现短暂遮挡。",
                }
            ],
        },
        locale="en-US",
    )


def test_analyzer_system_and_user_prompts_match_structure_digest_and_rerun() -> None:
    system_prompt, user_prompt = _render_analyzer()

    assert (_digest(system_prompt), _digest(user_prompt)) == (
        ANALYZER_SYSTEM_SHA256,
        ANALYZER_USER_SHA256,
    )
    assert _render_analyzer() == (system_prompt, user_prompt)
    for marker in (
        "你是家庭监控视频识别助手",
        "5. 事件粒度：连续同类活动尽量合并，仅在明显变化时拆分。",
        (
            "6. 时间规则：offset_start_sec / offset_end_sec "
            "以当前输入视频片段起点为 0 秒，不是 session 起点。"
        ),
        '"session_summary"',
        '"analysis_notes"',
    ):
        assert marker in system_prompt
    for marker in (
        "家庭上下文：",
        "摄像头=米家NAS; 名称=客厅摄像头; 位置=客厅; 备注=电视屏幕会反光.",
        "上一段在场主体=爸爸",
        "session_id=701; source_id=70; start=2026-11-25T10:00:00",
        "strategy_note=优先归纳真实变化",
    ):
        assert marker in user_prompt
    assert user_prompt.index("家庭上下文：") < user_prompt.index("摄像头上下文：")
    assert user_prompt.index("摄像头上下文：") < user_prompt.index("任务上下文：")


def test_qa_system_prompt_matches_digest_structure_and_english_locale() -> None:
    prompt = _render_qa()

    assert _digest(prompt) == QA_SYSTEM_SHA256
    assert _render_qa() == prompt
    for marker in (
        "你是家庭安防问答助手。",
        "事件类型说明:",
        "规则:",
        "Please respond in English.",
        "Use a warm, natural tone, like a conversation between family members.",
        "已知主体: 爸爸、豆豆",
        "当前时间: 2026-11-26T08:00:00+08:00",
        "总事件数: 7",
    ):
        assert marker in prompt
    assert prompt.index("规则:") < prompt.index("家庭信息:") < prompt.index("当前时间:")


def test_daily_summary_prompt_matches_digest_structure_and_english_locale() -> None:
    system_prompt, user_prompt = _render_daily()

    assert (_digest(system_prompt), _digest(user_prompt)) == (
        DAILY_SYSTEM_SHA256,
        DAILY_USER_SHA256,
    )
    assert _render_daily() == (system_prompt, user_prompt)
    for marker in (
        "你是家庭监控日报总结助手",
        "9. 输出约束：仅输出 JSON 对象，不要输出额外说明文字。",
        "11. Please respond in English.",
        '"overall_summary"',
        '"subject_sections"',
        '"attention_items"',
    ):
        assert marker in system_prompt
    for marker in (
        "日期=2026-11-25; 时间范围=2026-11-25 00:00 ~ 2026-11-26 00:00（Asia/Shanghai）",
        "数据输入（紧凑版）：",
        "对象=豆豆(pet)",
        "未命中对象：爸爸",
        "镜头短暂遮挡",
    ):
        assert marker in user_prompt
    assert user_prompt.index("家庭上下文：") < user_prompt.index("任务上下文：")
    assert user_prompt.index("任务上下文：") < user_prompt.index("数据输入（紧凑版）：")


class _PromptGateway:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def chat_completion(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "橘色短毛猫"

    def close(self) -> None:
        return None


class _PromptFactory:
    def __init__(self) -> None:
        self.gateways: list[_PromptGateway] = []

    def build(self, **_kwargs: Any) -> _PromptGateway:
        gateway = _PromptGateway()
        self.gateways.append(gateway)
        return gateway


def test_entity_appearance_prompt_matches_real_use_case_message_snapshot(
    pg_db: Session, tmp_path: Path
) -> None:
    provider = LLMProvider(
        provider_name="prompt-vision",
        provider_type="vision_provider",
        api_base_url="https://prompt.example/v1",
        api_key="prompt-secret",
        model_name="prompt-model",
        enabled=True,
        supports_vision=True,
        supports_qa=False,
        is_default_vision=True,
    )
    pg_db.add(provider)
    image_path = tmp_path / "entity.jpg"
    image_path.write_bytes(b"entity-prompt-snapshot")
    entity = HomeEntityProfile(
        entity_type="pet",
        name="豆豆",
        role_type="cat",
        image_path=str(image_path),
    )
    pg_db.add(entity)
    pg_db.flush()
    factory = _PromptFactory()
    container = SimpleNamespace(llm_factory=factory)

    for _run in range(2):
        result = generate_entity_appearance_use_case(
            db=pg_db,
            entity_id=int(entity.id),
            locale="en-US",
            container=container,  # type: ignore[arg-type]
            entity_image_path_resolver=lambda _entity_id: str(image_path),
            entity_response_builder=lambda row: row,  # type: ignore[arg-type,return-value]
        )
        assert result.error_code == 0

    first_messages = factory.gateways[0].calls[0]["messages"]
    second_messages = factory.gateways[1].calls[0]["messages"]
    assert first_messages == second_messages
    assert len(first_messages) == 1
    assert first_messages[0]["role"] == "user"
    content = first_messages[0]["content"]
    assert [part["type"] for part in content] == ["text", "image_url"]
    text = content[0]["text"]
    assert text == (
        "请仔细观察图片中的宠物，用中文描述其外观特征。"
        "描述应包括：体型、毛发/发型发色、面部特征、常见穿着风格等可观察到的外观信息。"
        "只描述外观，不要推测性格或行为。"
        "描述控制在 150 字以内，语言简洁自然。"
    )
    for marker in ("体型", "毛发/发型发色", "面部特征", "常见穿着风格", "150 字以内"):
        assert marker in text
    assert content[1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/jpeg;base64,ZW50aXR5LXByb21wdC1zbmFwc2hvdA=="},
    }
