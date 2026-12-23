"""Orders SQLAlchemy model referencing catalog ex_products on shared Base."""

from __future__ import annotations

import sqlalchemy as sa

from supergraph import Base


class Order(Base):
    __tablename__ = "ex_orders"

    id = sa.Column(sa.Integer, primary_key=True, autoincrement=True)
    company_id = sa.Column(sa.Integer, nullable=False, index=True)
    product_id = sa.Column(sa.Integer, sa.ForeignKey("ex_products.id"), nullable=False, index=True)
    qty = sa.Column(sa.Integer, nullable=False)
    total_cents = sa.Column(sa.Integer, nullable=False)
    status = sa.Column(sa.String(32), nullable=False, default="confirmed")
    is_active = sa.Column(sa.Boolean, nullable=False, default=True)
