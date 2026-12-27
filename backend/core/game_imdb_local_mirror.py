# ruff: noqa: F401,F821
"""Compatibility facade for the extracted IMDb local mirror package."""
import inspect
from functools import wraps
from core import game_imdb_mirror as _mirror
globals().update(_mirror.exported_globals())
_IMPLEMENTATIONS = dict(_mirror._IMPLEMENTATIONS)
def _sync_facade_globals():
    for _name in _mirror._EXPORTED_NAMES:
        if _name in globals(): _mirror.set_global(_name, globals()[_name])
def _make_proxy(name, implementation):
    if inspect.iscoroutinefunction(implementation):
        async def proxy(*args, **kwargs):
            _sync_facade_globals(); return await _IMPLEMENTATIONS[name](*args, **kwargs)
    else:
        def proxy(*args, **kwargs):
            _sync_facade_globals(); return _IMPLEMENTATIONS[name](*args, **kwargs)
    proxy = wraps(implementation)(proxy); proxy.__name__ = name; proxy.__qualname__ = name; proxy._compat_proxy = True
    return proxy
for _name, _implementation in _IMPLEMENTATIONS.items(): globals()[_name] = _make_proxy(_name, _implementation)
__all__ = sorted(_mirror._EXPORTED_NAMES)
