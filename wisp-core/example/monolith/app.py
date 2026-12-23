"""Reference Wisp/Supergraph Monolith entrypoint (catalog + orders)."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import Request

from supergraph import Principal, create_monolith_app, domain_from_package


def resolve_principal(request: Request) -> Principal:
    """Header-driven IAM principal resolver for local dev and E2E verification."""
    role = request.headers.get("x-role", "superadmin")
    company_raw = request.headers.get("x-company-id")
    extra: dict = {}
    if company_raw:
        extra["company_ids"] = [int(c.strip()) for c in company_raw.split(",") if c.strip()]
    if role == "superadmin":
        extra["is_superadmin"] = True
    return Principal(id=1, roles=[role], extra=extra)


def build_app(database_url: str | None = None):
    resolved_db = database_url or os.getenv(
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{Path(__file__).resolve().parent / 'example_monolith.db'}",
    )
    domains = [
        domain_from_package("catalog", "domains.catalog", rbac_module="catalog"),
        domain_from_package("orders", "domains.orders", rbac_module="sales"),
    ]
    return create_monolith_app(
        domains=domains,
        title="Wisp Reference Monolith",
        database_url=resolved_db,
        playground=True,
        get_principal_override=resolve_principal,
    )


app = build_app()
