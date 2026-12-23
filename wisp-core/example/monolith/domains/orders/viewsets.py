"""Orders ViewSet with company_id tenant isolation."""

from __future__ import annotations

from supergraph import AccessConfig, ModelViewSet

from .models import Order


class OrderViewSet(ModelViewSet):
    model = Order
    access = AccessConfig.direct("company_id")
