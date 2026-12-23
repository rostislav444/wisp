"""Backwards-compatibility alias forwarding ``supergraph.*`` to ``wisp.*``.

Ensures legacy projects importing ``supergraph`` or any submodule
(e.g. ``from supergraph.api.router import ...``) resolve directly to the
identical ``wisp`` module objects with zero duplicated singletons.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import sys

import wisp as _wisp


class _SupergraphAliasLoader(importlib.abc.Loader):
    def __init__(self, target_name: str):
        self.target_name = target_name

    def create_module(self, spec):
        mod = importlib.import_module(self.target_name)
        sys.modules[spec.name] = mod
        return mod

    def exec_module(self, module):
        return None


class _SupergraphAliasFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname: str, path=None, target=None):
        if not fullname.startswith("supergraph."):
            return None
        target_name = "wisp." + fullname[len("supergraph.") :]
        target_spec = importlib.util.find_spec(target_name)
        if target_spec is None:
            return None
        return importlib.machinery.ModuleSpec(
            name=fullname,
            loader=_SupergraphAliasLoader(target_name),
            is_package=target_spec.submodule_search_locations is not None,
        )


if not any(isinstance(f, _SupergraphAliasFinder) for f in sys.meta_path):
    sys.meta_path.insert(0, _SupergraphAliasFinder())

__version__ = _wisp.__version__
__all__ = list(_wisp.__all__)
__path__ = list(_wisp.__path__)


def __getattr__(name: str):
    return getattr(_wisp, name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(dir(_wisp)))
