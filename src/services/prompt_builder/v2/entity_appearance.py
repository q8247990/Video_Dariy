"""Entity-appearance prompt builder (Jinja2 template).

The prompt has one stable section containing only the entity-type label as a
per-call primitive. Keeping the complete prose in the template preserves the
legacy Chinese output byte-for-byte for both pets and family members.
"""

from src.services.prompt_builder.engine import render_template


def build_entity_appearance_prompt(*, entity_type: str) -> str:
    """Build the appearance-description user prompt for an entity type."""
    entity_label = "宠物" if entity_type == "pet" else "家庭成员"
    return render_template(
        "entity_appearance/appearance.j2",
        strict=True,
        entity_label=entity_label,
    )
