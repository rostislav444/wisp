"""Catalog ViewSets."""

from __future__ import annotations

from wisp import ModelViewSet

from .models import Brand, Product


class BrandViewSet(ModelViewSet):
    model = Brand


class ProductViewSet(ModelViewSet):
    model = Product
