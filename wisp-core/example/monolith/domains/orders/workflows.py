"""Orders workflows executing across catalog and orders in one DB transaction."""

from __future__ import annotations

import sqlalchemy as sa
from pydantic import BaseModel, Field

from domains.catalog.models import Product
from supergraph import Workflow

from .models import Order


class CreateOrderInput(BaseModel):
    company_id: int = Field(ge=1)
    product_id: int = Field(ge=1)
    qty: int = Field(ge=1)


class CreateOrderOutput(BaseModel):
    order_id: int
    total_cents: int
    sku: str


class CreateOrderWorkflow(Workflow):
    name = "orders.create_order"
    description = "Create a tenant-scoped order using current catalog price"
    input_schema = CreateOrderInput
    output_schema = CreateOrderOutput

    async def execute(self, input: CreateOrderInput, session) -> CreateOrderOutput:
        res = await session.execute(sa.select(Product).where(Product.id == input.product_id))
        product = res.scalar_one_or_none()
        if product is None:
            raise ValueError(f"Product {input.product_id} not found")
        total_cents = int(product.price_cents) * int(input.qty)
        order = Order(
            company_id=input.company_id,
            product_id=product.id,
            qty=input.qty,
            total_cents=total_cents,
            status="confirmed",
        )
        session.add(order)
        await session.flush()
        return CreateOrderOutput(order_id=order.id, total_cents=total_cents, sku=product.sku)
