"""Model auto-discovery for monolith and distributed Supergraph layouts."""

from __future__ import annotations

import importlib
import pkgutil
import sys
from collections.abc import Sequence
from pathlib import Path

_SKIP_PARTS = frozenset({"migrations", "tests", "__pycache__", "alembic"})


class MigrationDiscoveryError(RuntimeError):
    """Raised when an explicitly configured model module fails to import."""


def discover_models(
    *,
    model_modules: Sequence[str] | None = None,
    project_root: Path | None = None,
    domains_dir: Path | None = None,
    services_dir: Path | None = None,
    service: str | None = None,
) -> list[str]:
    """Import SQLAlchemy model modules so they register on ``Base.metadata``.

    Supports:
    - Explicit module/package dotted paths (``model_modules``).
    - Monolith mode (``service=None``): scans ``domains/*/models`` and
      ``services/*/models`` plus root ``models`` under ``project_root``.
    - Distributed mode (``service="<name>"``): scans only the target service.
    """
    root = (project_root or Path.cwd()).resolve()
    _ensure_sys_path(root)

    imported: list[str] = []
    seen: set[str] = set()

    for mod_name in model_modules or ():
        _import_tree(mod_name, imported, seen, strict=True)

    if service:
        _discover_single_service(root, service, domains_dir, services_dir, imported, seen)
    else:
        _discover_monolith_trees(root, domains_dir, services_dir, imported, seen)

    return imported


def _ensure_sys_path(root: Path) -> None:
    root_str = str(root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)


def _discover_single_service(
    root: Path,
    service: str,
    domains_dir: Path | None,
    services_dir: Path | None,
    imported: list[str],
    seen: set[str],
) -> None:
    candidates = [
        (services_dir or root / "services") / service,
        (domains_dir or root / "domains") / service,
    ]
    for svc_path in candidates:
        if not svc_path.is_dir():
            continue
        _ensure_sys_path(svc_path)
        _import_models_under_dir(svc_path, root, imported, seen)
        return


def _discover_monolith_trees(
    root: Path,
    domains_dir: Path | None,
    services_dir: Path | None,
    imported: list[str],
    seen: set[str],
) -> None:
    for container in (
        domains_dir or root / "domains",
        services_dir or root / "services",
    ):
        if not container.is_dir():
            continue
        for child in sorted(container.iterdir()):
            if child.is_dir() and not child.name.startswith(("_", ".")):
                _import_models_under_dir(child, root, imported, seen)

    if (root / "models.py").is_file() or (root / "models" / "__init__.py").is_file():
        _import_tree("models", imported, seen, strict=False)


def _import_models_under_dir(
    target_dir: Path,
    root: Path,
    imported: list[str],
    seen: set[str],
) -> None:
    has_models_file = (target_dir / "models.py").is_file()
    has_models_pkg = (target_dir / "models" / "__init__.py").is_file()
    if not has_models_file and not has_models_pkg:
        return

    mod_prefix = _module_prefix_for(target_dir, root)
    target_mod = f"{mod_prefix}.models" if mod_prefix else "models"
    _import_tree(target_mod, imported, seen, strict=False)


def _module_prefix_for(target_dir: Path, root: Path) -> str:
    try:
        rel = target_dir.resolve().relative_to(root)
    except ValueError:
        _ensure_sys_path(target_dir.parent)
        return target_dir.name
    return ".".join(rel.parts)


def _import_tree(
    module_name: str,
    imported: list[str],
    seen: set[str],
    *,
    strict: bool,
) -> None:
    if module_name in seen or _should_skip(module_name):
        return
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        if strict:
            raise MigrationDiscoveryError(
                f"Failed to import model module '{module_name}': {exc}"
            ) from exc
        return

    seen.add(module_name)
    imported.append(module_name)

    pkg_path = getattr(module, "__path__", None)
    if pkg_path is None:
        return

    for info in pkgutil.walk_packages(pkg_path, prefix=f"{module_name}."):
        if _should_skip(info.name) or info.name in seen:
            continue
        try:
            importlib.import_module(info.name)
            seen.add(info.name)
            imported.append(info.name)
        except Exception as exc:
            if strict:
                raise MigrationDiscoveryError(
                    f"Failed to import model submodule '{info.name}': {exc}"
                ) from exc


def _should_skip(module_name: str) -> bool:
    parts = set(module_name.split("."))
    return bool(parts & _SKIP_PARTS)
