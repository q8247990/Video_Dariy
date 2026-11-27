"""Entity-appearance prompt migration snapshots and failure semantics."""

import pytest
from jinja2 import TemplateNotFound, UndefinedError

from src.services.prompt_builder.engine import render_template
from src.services.prompt_builder.v2.entity_appearance import build_entity_appearance_prompt


@pytest.mark.parametrize(
    ("entity_type", "expected"),
    [
        (
            "pet",
            "请仔细观察图片中的宠物，用中文描述其外观特征。"
            "描述应包括：体型、毛发/发型发色、面部特征、常见穿着风格等可观察到的外观信息。"
            "只描述外观，不要推测性格或行为。"
            "描述控制在 150 字以内，语言简洁自然。",
        ),
        (
            "member",
            "请仔细观察图片中的家庭成员，用中文描述其外观特征。"
            "描述应包括：体型、毛发/发型发色、面部特征、常见穿着风格等可观察到的外观信息。"
            "只描述外观，不要推测性格或行为。"
            "描述控制在 150 字以内，语言简洁自然。",
        ),
    ],
)
def test_entity_appearance_prompt_matches_pre_move_bytes(
    entity_type: str,
    expected: str,
) -> None:
    actual = build_entity_appearance_prompt(entity_type=entity_type)

    assert actual.encode("utf-8") == expected.encode("utf-8")


def test_entity_appearance_template_missing_variable_raises() -> None:
    with pytest.raises(UndefinedError, match="entity_label"):
        render_template("entity_appearance/appearance.j2", strict=True)


def test_entity_appearance_template_missing_file_raises() -> None:
    with pytest.raises(TemplateNotFound):
        render_template(
            "entity_appearance/missing.j2",
            strict=True,
            entity_label="宠物",
        )
