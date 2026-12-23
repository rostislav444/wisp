"""
Supergraph Signals — cross-service event communication via Redis pub/sub.

Services publish events after workflow completion.
Other services subscribe with @on_event handlers.
"""

from .decorator import on_event, get_handlers, all_channels, all_handlers, clear_registry
from .discovery import discover_signal_module_names, discover_signal_modules
from .listener import SignalListener

__all__ = [
    "on_event",
    "get_handlers",
    "all_channels",
    "all_handlers",
    "clear_registry",
    "discover_signal_module_names",
    "discover_signal_modules",
    "SignalListener",
]
