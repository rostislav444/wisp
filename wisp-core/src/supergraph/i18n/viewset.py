"""
TranslatableViewSet — extends ModelViewSet with translation support.

Adds:
    - Auto-registration of the Translation model as a separate entity
    - Translation-aware query: pass lang="uk" to get translated field values
    - Auto-creation of translation records on create/update
"""

from __future__ import annotations

from typing import Optional, List

from supergraph.viewsets.base import ModelViewSet


class TranslatableViewSet(ModelViewSet):
    """
    ViewSet for translatable models.

    Usage:
        class CategoryViewSet(TranslatableViewSet):
            model = Category
            service = "categories"
            languages = ["uk", "en"]
            default_language = "uk"

    The ViewSet automatically:
    1. Exports translatable field metadata in schema
    2. Registers CategoryTranslation as a companion entity
    """

    # Override in subclass
    languages: list[str] = ["uk", "en"]
    default_language: str = "uk"

    @classmethod
    def get_translation_viewset(cls) -> type[ModelViewSet] | None:
        """
        Create a companion ViewSet for the translation model.
        Returns None if model has no translatable fields.
        """
        from .factory import get_translation_model

        translation_model = get_translation_model(cls.model)
        if not translation_model:
            return None

        # Dynamically create a ViewSet for the translation model
        viewset_name = f"{cls.model.__name__}TranslationViewSet"
        viewset = type(viewset_name, (ModelViewSet,), {
            "model": translation_model,
            "service": cls.get_service(),
            "fields_exclude": ["created_at", "updated_at"],
        })
        # Fix mutable class defaults
        viewset.relations = {}
        viewset.filter_overrides = {}
        viewset.access = ModelViewSet.access

        return viewset

    @classmethod
    def to_entity_dict(cls) -> dict:
        """Extend entity dict with translation metadata."""
        entity = super().to_entity_dict()

        # Add i18n metadata
        translatable_fields = cls.model.get_translatable_fields()
        if translatable_fields:
            entity["i18n"] = {
                "translatable_fields": translatable_fields,
                "languages": cls.languages,
                "default_language": cls.default_language,
            }

        return entity
