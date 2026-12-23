"""
Auto-discovery of Workflow subclasses in a service.

Scans a module/package for Workflow subclasses and registers them.
"""

from __future__ import annotations

import importlib
import inspect
import logging
import pkgutil
from pathlib import Path
from typing import Optional

from .base import Workflow

logger = logging.getLogger(__name__)


def discover_workflows(
    package_path: str,
    package_name: str = "workflows",
    redis_url: Optional[str] = None,
) -> dict[str, Workflow]:
    """
    Discover and instantiate all Workflow subclasses in a package.

    Args:
        package_path: Filesystem path to the workflows/ directory.
        package_name: Python package name for imports (default: "workflows").
        redis_url: Redis URL for event publishing.

    Returns:
        Dict of workflow_name → Workflow instance.
    """
    workflows: dict[str, Workflow] = {}
    package_dir = Path(package_path)

    if not package_dir.exists():
        return workflows

    for finder, module_name, is_pkg in pkgutil.iter_modules([str(package_dir)]):
        if module_name.startswith("_"):
            continue

        try:
            module = importlib.import_module(f"{package_name}.{module_name}")
        except Exception as e:
            logger.warning(f"Failed to import workflow module '{module_name}': {e}")
            continue

        for attr_name, attr in inspect.getmembers(module, inspect.isclass):
            if (
                issubclass(attr, Workflow)
                and attr is not Workflow
                and attr.name  # must have a name
            ):
                instance = attr()
                instance.configure(redis_url=redis_url)
                workflows[instance.name] = instance
                logger.info(f"Registered workflow: {instance.name}")

    return workflows


__all__ = ["discover_workflows"]
