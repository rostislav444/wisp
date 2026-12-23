"""
TranslatableMixin — mark SQLAlchemy model fields as translatable.

Fields with `info={"translatable": True}` on Column will be auto-detected
and corresponding Translation model will be generated.
"""

from sqlalchemy import inspect as sa_inspect


class TranslatableMixin:
    """
    Mixin for SQLAlchemy models that need translation support.

    Mark columns as translatable via Column info dict:

        name = Column(String(255), info={"translatable": True})

    The mixin provides class methods to introspect which fields
    are translatable, used by the translation model factory.
    """

    # Override in subclass to exclude specific fields from translation
    exclude_translation: list[str] = []

    @classmethod
    def get_translatable_fields(cls) -> list[str]:
        """Return list of field names marked as translatable."""
        mapper = sa_inspect(cls)
        fields = []
        for column in mapper.columns:
            if column.info.get("translatable") and column.key not in cls.exclude_translation:
                fields.append(column.key)
        return fields

    @classmethod
    def get_translatable_columns(cls) -> dict:
        """Return dict of field_name -> column for translatable fields."""
        mapper = sa_inspect(cls)
        result = {}
        for column in mapper.columns:
            if column.info.get("translatable") and column.key not in cls.exclude_translation:
                result[column.key] = column
        return result

    @classmethod
    def is_translatable(cls) -> bool:
        """Check if this model has any translatable fields."""
        return len(cls.get_translatable_fields()) > 0
