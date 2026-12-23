"""
Auto-discovery of `@on_event` signal-handler modules in a service.

Mirrors `supergraph.workflows.discovery.discover_workflows` (same
`pkgutil.iter_modules` mechanism, same restart-trap canon): a service's
`signals/` package no longer needs a hand-maintained list of `from . import
on_xxx` lines. Every `on_*.py` file next to this package's `__init__.py` is
imported automatically, which is what makes its module-level `@on_event(...)`
decorators run and register into `supergraph.signals.decorator._registry`.

Why this exists (accounting-1c-parity §98/§125): the previous mechanism was
an EXPLICIT import list in `services/accounting/signals/__init__.py`. A new
`on_*.py` file that forgot a matching `from . import on_new_thing` line
imported nothing, registered nothing, and the handler silently never fired
— no error, no log, just a channel with zero subscribers. W89 (hr-tail loans,
§98) could have lost the loan-disbursement handler exactly this way. The
guard test `test_signal_handlers_autodiscovered.py` makes that class of
mistake impossible to land unnoticed: it compares `on_*.py` files on disk
against `all_channels()`/registered handler modules and fails red on any gap.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
from pathlib import Path

logger = logging.getLogger(__name__)


def discover_signal_module_names(
    package_dir: str | Path,
    package_name: str,
) -> list[str]:
    """
    List dotted module names for every `on_*.py` file in `package_dir`.

    Args:
        package_dir: Filesystem path to the `signals/` directory (i.e.
            `Path(__file__).parent` from that package's `__init__.py`).
        package_name: Python package name to prefix (i.e. `__name__` from
            that same `__init__.py`).

    Returns:
        Sorted list of `f"{package_name}.{module_name}"` for every top-level
        module whose name starts with `on_` (the project-wide naming
        convention for signal-handler files — see any `signals/on_*.py`).
        Sorted so import order (and therefore handler registration order
        within a channel) is deterministic across runs.
    """
    names: list[str] = []
    package_path = Path(package_dir)
    if not package_path.exists():
        return names

    for _finder, module_name, is_pkg in pkgutil.iter_modules([str(package_path)]):
        if is_pkg:
            continue
        if not module_name.startswith("on_"):
            continue
        names.append(f"{package_name}.{module_name}")

    return sorted(names)


def discover_signal_modules(
    package_dir: str | Path,
    package_name: str,
) -> list[str]:
    """
    Import every `on_*.py` module in `package_dir` to trigger `@on_event`
    registration, and return the dotted names that were attempted.

    A module that fails to import logs a warning and is skipped — same
    fail-soft contract `discover_workflows` uses — so one broken handler
    file does not prevent the rest of the service's signal handlers (or the
    service itself) from starting.

    Sanity check (§98 "must not stay silent"): after import, every
    discovered module is checked against the global registry
    (`supergraph.signals.decorator._registry`) — a module that imported
    without raising but registered NO handler under its own name (typo'd
    decorator, decorator accidentally removed, handler defined but never
    decorated, ...) logs an ERROR naming the exact file. This is the
    process-startup half of the guard; the test-time half is each service's
    `test_signal_handlers_autodiscovered.py`.

    Returns:
        The list of dotted module names that were found (whether or not
        each one imported cleanly) — the guard test uses this to compare
        against `all_channels()`-derived handler modules.
    """
    names = discover_signal_module_names(package_dir, package_name)
    for mod_name in names:
        try:
            importlib.import_module(mod_name)
        except Exception as e:  # noqa: BLE001 — fail-soft, mirrors discover_workflows
            logger.warning(f"Failed to import signal module '{mod_name}': {e}")

    _warn_about_silent_modules(names)
    return names


def _warn_about_silent_modules(discovered_module_names: list[str]) -> None:
    """Log an ERROR for any discovered `on_*` module that ended up with zero
    registered handlers — the module imported (no exception), but nothing
    it defines is subscribed to anything. Deliberately non-fatal: raising
    here would take down the whole service over one dead file, which is
    worse than the silent-loss bug this replaces. The log line is the
    contract; catching it is the job of whoever watches service logs (or,
    reliably, the per-service pytest guard)."""
    from .decorator import all_channels, get_handlers

    registered_module_leaf_names: set[str] = set()
    for channel in all_channels():
        for handler in get_handlers(channel):
            registered_module_leaf_names.add(handler.__module__.rsplit(".", 1)[-1])

    for dotted in discovered_module_names:
        leaf = dotted.rsplit(".", 1)[-1]
        if leaf not in registered_module_leaf_names:
            logger.error(
                f"signals: module '{dotted}' was discovered and imported but "
                f"registered ZERO @on_event handlers — this file exists on "
                f"disk but no channel will ever call it (§98 silent-handler-"
                f"loss trap). Check for a missing/mistyped @on_event(...) "
                f"decorator."
            )


__all__ = ["discover_signal_module_names", "discover_signal_modules"]
