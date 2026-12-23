"""Domain module descriptor and package loader for Supergraph monoliths."""

from __future__ import annotations

import importlib
import inspect
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any, Callable

from fastapi import APIRouter

from ..viewsets import ModelViewSet, Subscription
from ..workflows import Workflow, discover_workflows


@dataclass
class DomainModule:
    """Declarative bundle of one business domain inside a Supergraph monolith.

    All fields are optional except ``name``. Pass explicit classes/instances or
    dotted module names; ``create_monolith_app`` wires models, viewsets,
    workflows, signals, custom FastAPI routers, and lifecycle hooks onto a
    single shared database with zero cross-domain HTTP hops.
    """

    name: str
    models: Sequence[Any] = field(default_factory=tuple)
    viewsets: Sequence[type] = field(default_factory=tuple)
    workflows: Sequence[Any] = field(default_factory=tuple)
    workflows_package: str | None = None
    workflow_jobs_model: type | None = None
    signals: Sequence[Any] = field(default_factory=tuple)
    routers: Sequence[APIRouter] = field(default_factory=tuple)
    router_prefix: str = ""
    on_startup: Sequence[Callable[[], Any]] = field(default_factory=tuple)
    on_shutdown: Sequence[Callable[[], Any]] = field(default_factory=tuple)
    rbac_module: str | None = None


def domain_from_package(
    name: str,
    package: str | ModuleType,
    *,
    router_prefix: str = "",
    rbac_module: str | None = None,
) -> DomainModule:
    """Build a ``DomainModule`` by convention from a Python package.

    Looks for optional submodules ``models``, ``viewsets``, ``workflows``,
    ``signals``, and ``router`` (or ``routes``) inside ``package``.
    """
    pkg = importlib.import_module(package) if isinstance(package, str) else package
    pkg_name = pkg.__name__

    models_mod = _try_import(f"{pkg_name}.models")
    viewsets_mod = _try_import(f"{pkg_name}.viewsets")
    workflows_mod = _try_import(f"{pkg_name}.workflows")
    signals_mod = _try_import(f"{pkg_name}.signals")
    router_mod = _try_import(f"{pkg_name}.router") or _try_import(f"{pkg_name}.routes")

    return DomainModule(
        name=name,
        models=(models_mod,) if models_mod is not None else (),
        viewsets=_extract_viewsets(viewsets_mod),
        workflows=_extract_workflows(workflows_mod),
        signals=(signals_mod,) if signals_mod is not None else (),
        routers=_extract_routers(router_mod),
        router_prefix=router_prefix,
        on_startup=_extract_hook(pkg, "on_startup"),
        on_shutdown=_extract_hook(pkg, "on_shutdown"),
        rbac_module=rbac_module,
    )


def resolve_domain_workflows(
    domain: DomainModule,
    *,
    redis_url: str | None,
    get_session: Callable,
) -> dict[str, Workflow]:
    """Instantiate and configure all workflows belonging to ``domain``."""
    resolved: dict[str, Workflow] = {}

    if domain.workflows_package:
        pkg = importlib.import_module(domain.workflows_package)
        pkg_dir = Path(pkg.__file__).resolve().parent if getattr(pkg, "__file__", None) else Path.cwd()
        discovered = discover_workflows(str(pkg_dir), domain.workflows_package, redis_url)
        resolved.update(discovered)

    for entry in domain.workflows:
        wf = _coerce_workflow(entry)
        wf_name = wf.name or wf.__class__.__name__
        resolved[wf_name] = wf

    for wf in resolved.values():
        wf.configure(
            redis_url=redis_url,
            job_model=domain.workflow_jobs_model,
            get_session=get_session,
            service_name=domain.name,
        )
    return resolved


def import_domain_modules(entries: Sequence[Any]) -> None:
    """Import any dotted module path strings so SQLAlchemy models/signals register."""
    for entry in entries:
        if isinstance(entry, str):
            importlib.import_module(entry)


def _try_import(dotted: str) -> ModuleType | None:
    try:
        return importlib.import_module(dotted)
    except ModuleNotFoundError as exc:
        if exc.name == dotted:
            return None
        raise


def _extract_viewsets(mod: ModuleType | None) -> tuple[type, ...]:
    if mod is None:
        return ()
    explicit = getattr(mod, "VIEWSETS", None)
    if explicit is not None:
        return tuple(explicit)
    found: list[type] = []
    for _, obj in inspect.getmembers(mod, inspect.isclass):
        if obj.__module__ != mod.__name__:
            continue
        if issubclass(obj, (ModelViewSet, Subscription)) and obj not in (ModelViewSet, Subscription):
            if issubclass(obj, ModelViewSet) and getattr(obj, "model", None) is None:
                continue
            found.append(obj)
    return tuple(found)


def _extract_workflows(mod: ModuleType | None) -> tuple[Any, ...]:
    if mod is None:
        return ()
    explicit = getattr(mod, "WORKFLOWS", None)
    if explicit is not None:
        return tuple(explicit)
    found: list[type] = []
    for _, obj in inspect.getmembers(mod, inspect.isclass):
        if obj.__module__ != mod.__name__:
            continue
        if issubclass(obj, Workflow) and obj is not Workflow:
            found.append(obj)
    return tuple(found)


def _extract_routers(mod: ModuleType | None) -> tuple[APIRouter, ...]:
    if mod is None:
        return ()
    explicit = getattr(mod, "ROUTERS", None)
    if explicit is not None:
        return tuple(explicit)
    single = getattr(mod, "router", None)
    if isinstance(single, APIRouter):
        return (single,)
    return ()


def _extract_hook(mod: ModuleType, attr: str) -> tuple[Callable[[], Any], ...]:
    hook = getattr(mod, attr, None)
    if callable(hook):
        return (hook,)
    return ()


def _coerce_workflow(entry: Any) -> Workflow:
    if isinstance(entry, Workflow):
        return entry
    if isinstance(entry, type) and issubclass(entry, Workflow):
        return entry()
    raise TypeError(f"Expected Workflow subclass or instance, got {entry!r}")
