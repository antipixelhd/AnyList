# ruff: noqa: F401,F821
"""Compatibility facade for the focused synchronization package.

The implementation lives under :mod:`core.sync`. This module intentionally keeps
legacy symbols and late-bound patchability used by jobs, routers, and tests.
"""

import inspect

from core import sync as _sync

# Re-export shared dependencies, constants, models, and implementation symbols.
globals().update(_sync.exported_globals())

_IMPLEMENTATIONS = dict(_sync._IMPLEMENTATIONS)


def _sync_facade_globals() -> None:
    for _name in _sync._EXPORTED_NAMES:
        if _name not in globals():
            continue
        _value = globals()[_name]
        if getattr(_value, "_server_sync_proxy", False) is True:
            _value = _IMPLEMENTATIONS.get(_name, _value)
        _sync.set_global(_name, _value)


def _make_proxy(name, implementation):
    if inspect.iscoroutinefunction(implementation):
        async def proxy(*args, **kwargs):
            _sync_facade_globals()
            return await _IMPLEMENTATIONS[name](*args, **kwargs)
    else:
        def proxy(*args, **kwargs):
            _sync_facade_globals()
            return _IMPLEMENTATIONS[name](*args, **kwargs)
    proxy.__name__ = name
    proxy.__qualname__ = name
    proxy.__doc__ = implementation.__doc__
    proxy._server_sync_proxy = True
    return proxy


for _name, _implementation in _IMPLEMENTATIONS.items():
    globals()[_name] = _make_proxy(_name, _implementation)

__all__ = sorted(_sync._EXPORTED_NAMES)
