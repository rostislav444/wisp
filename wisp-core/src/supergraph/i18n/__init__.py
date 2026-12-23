"""
Supergraph i18n — automatic model translation support.

Usage in service models:

    from supergraph.i18n import TranslatableMixin, translatable

    class Category(BaseModel, TranslatableMixin):
        __tablename__ = "categories"
        name = Column(String(255), info={"translatable": True})
        slug = Column(String(255))
        description = Column(Text, info={"translatable": True})

Then in service setup:

    from supergraph.i18n import create_translation_tables

    # After all models are imported, call once:
    translation_models = create_translation_tables(Base, ["uk", "en"])

    # Register translation models in entity_map alongside main models:
    entity_map = {
        "Category": Category,
        "CategoryTranslation": CategoryTranslation,  # auto-created
    }

The framework auto-creates `{Model}Translation` table with:
    - parent_id (FK to parent)
    - language_code (CharField)
    - All translatable fields (nullable copies)
    - unique_together(parent_id, language_code)
"""

from .mixin import TranslatableMixin
from .factory import create_translation_tables, get_translation_model
from .viewset import TranslatableViewSet

__all__ = [
    "TranslatableMixin",
    "create_translation_tables",
    "get_translation_model",
    "TranslatableViewSet",
]
