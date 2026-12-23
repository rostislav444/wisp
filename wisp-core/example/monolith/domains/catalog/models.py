"""Catalog SQLAlchemy models (Brand, Product) on shared supergraph.Base."""

from __future__ import annotations

import sqlalchemy as sa

from supergraph import Base


class Brand(Base):
    __tablename__ = "ex_brands"

    id = sa.Column(sa.Integer, primary_key=True, autoincrement=True)
    slug = sa.Column(sa.String(64), nullable=False, unique=True)
    name = sa.Column(sa.String(120), nullable=False)
    country = sa.Column(sa.String(2), nullable=True, index=True)
    is_active = sa.Column(sa.Boolean, nullable=False, default=True)


class Product(Base):
    __tablename__ = "ex_products"

    id = sa.Column(sa.Integer, primary_key=True, autoincrement=True)
    brand_id = sa.Column(sa.Integer, sa.ForeignKey("ex_brands.id"), nullable=False, index=True)
    sku = sa.Column(sa.String(64), nullable=False, unique=True)
    title = sa.Column(sa.String(200), nullable=False)
    status = sa.Column(
        sa.Enum("draft", "published", "archived", name="ex_product_status", create_constraint=True),
        nullable=False,
        default="published",
    )
    price_cents = sa.Column(sa.Integer, nullable=False)
    is_active = sa.Column(sa.Boolean, nullable=False, default=True)
