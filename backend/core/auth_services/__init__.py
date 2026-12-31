# ruff: noqa: F401,F403,F405,F722,F811
"""Focused implementation modules with a shared compatibility namespace."""
import inspect
from importlib import import_module

_MODULES = tuple(import_module(f"{__name__}.{name}") for name in ('account_lifecycle', 'page_context', 'settings_connections', 'integrations_security', 'two_factor_devices'))
_SHARED = import_module(f"{__name__}._shared")

# Make every module see all symbols after import, including cross-module helpers.
for _module in _MODULES:
    for _source in (_SHARED, *_MODULES):
        for _name, _value in vars(_source).items():
            if not _name.startswith("__"):
                _module.__dict__.setdefault(_name, _value)
                _SHARED.__dict__.setdefault(_name, _value)

_IMPLEMENTATIONS = {}
_EXPORTED_NAMES = set()
for _module in (_SHARED, *_MODULES):
    for _name, _value in vars(_module).items():
        if _name.startswith("__"):
            continue
        _EXPORTED_NAMES.add(_name)
        if inspect.isfunction(_value) and getattr(_value, "__module__", None) == _module.__name__:
            _IMPLEMENTATIONS[_name] = _value

def exported_globals():
    return {_name: next((getattr(_m, _name) for _m in (_SHARED, *_MODULES) if hasattr(_m, _name)), None) for _name in _EXPORTED_NAMES}

def set_global(name, value):
    for _module in (_SHARED, *_MODULES):
        setattr(_module, name, value)

__all__ = sorted(_EXPORTED_NAMES)
