# ruff: noqa: F401,F821
"""Compatibility facade for :mod:`core.history_services`.

Implementations remain in the extracted package while this module preserves
legacy imports and monkeypatch targets.
"""
import inspect
from functools import wraps
from core import history_services as _services

globals().update(_services.exported_globals())
_IMPLEMENTATIONS = dict(_services._IMPLEMENTATIONS)

def _sync_facade_globals():
    for _name in _services._EXPORTED_NAMES:
        if _name not in globals():
            continue
        _value = globals()[_name]
        if getattr(_value, "_compat_proxy", False):
            _value = _IMPLEMENTATIONS.get(_name, _value)
        _services.set_global(_name, _value)

def _make_proxy(name, implementation):
    if inspect.iscoroutinefunction(implementation):
        async def proxy(*args, **kwargs):
            _sync_facade_globals()
            return await _IMPLEMENTATIONS[name](*args, **kwargs)
    else:
        def proxy(*args, **kwargs):
            _sync_facade_globals()
            return _IMPLEMENTATIONS[name](*args, **kwargs)
    proxy = wraps(implementation)(proxy)
    proxy.__wrapped__ = getattr(implementation, "__wrapped__", implementation)
    proxy.__name__ = name
    proxy.__qualname__ = name
    proxy._compat_proxy = True
    return proxy

for _name, _implementation in _IMPLEMENTATIONS.items():
    globals()[_name] = _make_proxy(_name, _implementation)

# Route dependants point at facade proxies so legacy monkeypatches are honored.
for _route in getattr(router, "routes", ()):
    _endpoint_name = getattr(getattr(_route, "endpoint", None), "__name__", None)
    _proxy = globals().get(_endpoint_name)
    if _proxy is not None and getattr(_proxy, "_compat_proxy", False):
        _route.endpoint = _proxy
        if hasattr(_route, "dependant"):
            _route.dependant.call = _proxy

__all__ = sorted(_services._EXPORTED_NAMES)
