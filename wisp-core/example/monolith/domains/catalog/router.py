"""Custom REST endpoints for catalog (featured showcase and supplier import)."""

from __future__ import annotations

import sqlalchemy as sa
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from supergraph import get_session

from .models import Brand, Product

router = APIRouter(prefix="/api/catalog", tags=["catalog-rest"])


@router.get("/featured")
async def list_featured(session: AsyncSession = Depends(get_session)):
    res = await session.execute(
        sa.select(Product.id, Product.sku, Product.title, Product.price_cents)
        .where(Product.is_active.is_(True))
        .order_by(Product.price_cents.desc())
        .limit(5)
    )
    return {
        "items": [
            {"id": r.id, "sku": r.sku, "title": r.title, "price_cents": r.price_cents}
            for r in res.all()
        ]
    }


@router.post("/import")
async def import_supplier_feed(payload: dict, session: AsyncSession = Depends(get_session)):
    brand_slug = payload["brand_slug"]
    brand_name = payload.get("brand_name", brand_slug.title())
    existing = (
        await session.execute(sa.select(Brand).where(Brand.slug == brand_slug))
    ).scalar_one_or_none()
    if existing is None:
        existing = Brand(slug=brand_slug, name=brand_name, country=payload.get("country"))
        session.add(existing)
        await session.flush()

    created = 0
    for item in payload.get("products", []):
        prod = Product(
            brand_id=existing.id,
            sku=item["sku"],
            title=item["title"],
            price_cents=int(item["price_cents"]),
            status=item.get("status", "published"),
        )
        session.add(prod)
        created += 1
    await session.commit()
    return {"brand_id": existing.id, "imported": created}
