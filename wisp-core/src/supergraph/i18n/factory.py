"""
Translation model factory — auto-creates {Model}Translation tables.

Analogous to Django's create_translation_model() but for SQLAlchemy.
Dynamically generates translation model classes with:
    - parent_id FK to original model
    - language_code field
    - Copies of all translatable fields (nullable)
    - UniqueConstraint(parent_id, language_code)
"""

from __future__ import annotations

import sys
from typing import Any

from sqlalchemy import Column, String, Integer, ForeignKey, Text, UniqueConstraint
from sqlalchemy.orm import relationship

# Registry of auto-created translation models: {ModelName: TranslationModelClass}
_translation_registry: dict[str, type] = {}


def _copy_column(column) -> Column:
    """Create a nullable copy of a SQLAlchemy column for the translation table."""
    col_type = column.type.__class__.__name__.lower()

    if col_type in ("string", "varchar"):
        length = getattr(column.type, "length", 255) or 255
        return Column(String(length), nullable=True)
    elif col_type == "text":
        return Column(Text, nullable=True)
    else:
        # For other types, just make a Text column
        return Column(Text, nullable=True)


def create_translation_model(model_class, base_class, languages: list[str]) -> type:
    """
    Dynamically create a Translation model for a given SQLAlchemy model.

    Args:
        model_class: The parent model (must use TranslatableMixin)
        base_class: The SQLAlchemy Base class (DeclarativeBase)
        languages: List of language codes (e.g. ["uk", "en"])

    Returns:
        The dynamically created Translation model class
    """
    model_name = model_class.__name__
    translation_name = f"{model_name}Translation"

    # Check if already created
    if translation_name in _translation_registry:
        return _translation_registry[translation_name]

    parent_table = model_class.__tablename__
    translation_table = f"{parent_table}_translations"

    # Build columns dict for the new model
    attrs: dict[str, Any] = {
        "__tablename__": translation_table,
        "__table_args__": (
            UniqueConstraint("parent_id", "language_code", name=f"uq_{translation_table}_parent_lang"),
        ),
        # FK to parent
        "parent_id": Column(Integer, ForeignKey(f"{parent_table}.id", ondelete="CASCADE"), nullable=False),
        # Language code
        "language_code": Column(String(10), nullable=False),
        # Relationship back to parent
        "parent": relationship(model_name, backref="translations"),
    }

    # Copy translatable fields
    translatable_columns = model_class.get_translatable_columns()
    for field_name, column in translatable_columns.items():
        attrs[field_name] = _copy_column(column)

    # Create the model class dynamically
    # It inherits from the same Base as the parent model
    TranslationModel = type(translation_name, (base_class,), attrs)

    # Register in the parent model's module so SQLAlchemy can find it
    parent_module = sys.modules.get(model_class.__module__)
    if parent_module:
        setattr(parent_module, translation_name, TranslationModel)

    # Store in registry
    _translation_registry[translation_name] = TranslationModel

    # Store reference on parent model for easy access
    model_class._translation_model = TranslationModel
    model_class._translation_languages = languages

    return TranslationModel


def create_translation_tables(base_class, languages: list[str]) -> dict[str, type]:
    """
    Scan all models inheriting from TranslatableMixin and create translation tables.

    Call this AFTER all models are imported but BEFORE create_all().

    Args:
        base_class: The SQLAlchemy Base class (declarative_base() or DeclarativeBase subclass)
        languages: List of language codes (e.g. ["uk", "en"])

    Returns:
        Dict of {TranslationModelName: TranslationModelClass}
    """
    from .mixin import TranslatableMixin

    results = {}

    # Walk subclasses of TranslatableMixin to find all translatable models
    # This works regardless of how Base is defined
    def _walk_subclasses(cls):
        for sub in cls.__subclasses__():
            yield sub
            yield from _walk_subclasses(sub)

    for model_class in _walk_subclasses(TranslatableMixin):
        # Skip models without a table (truly abstract)
        if not hasattr(model_class, "__tablename__"):
            continue
        # Check it has a real table (not just inherited __tablename__ from abstract parent)
        if not model_class.__dict__.get("__tablename__") and getattr(model_class, "__abstract__", False):
            continue
        if not model_class.is_translatable():
            continue

        translation_model = create_translation_model(model_class, base_class, languages)
        results[translation_model.__name__] = translation_model

    return results


def get_translation_model(model_class) -> type | None:
    """Get the auto-created translation model for a given model class."""
    return getattr(model_class, "_translation_model", None)
