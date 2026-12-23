"""Catalog ViewSets."""

from __future__ import annotations

from supergraph import ModelViewSet

from .models import Brand, Product


class BrandViewSet(ModelViewSet):
    model = Brand


class ProductViewSet(ModelViewSet):
    model = Product
