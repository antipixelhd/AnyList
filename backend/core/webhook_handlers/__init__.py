# ruff: noqa: F401,F821
"""Focused webhook handlers with legacy facade support."""

from importlib import import_module

_MODULES = tuple(import_module(f"{__name__}.{name}") for name in ("_shared", "common", "jellyfin_emby", "collection", "plex", "kodi"))
_IMPLEMENTATIONS = {}
_EXPORTED_NAMES = set()
for _module in _MODULES:
    for _name, _value in vars(_module).items():
        if _name.startswith("__") or _name in {"_shared", "import_module"}:
            continue
        _EXPORTED_NAMES.add(_name)
        if callable(_value) and getattr(_value, "__module__", None) == _module.__name__:
            _IMPLEMENTATIONS[_name] = _value
for _target in _MODULES:
    for _source in _MODULES:
        for _name, _value in vars(_source).items():
            if _name.startswith("__"):
                continue
            _target.__dict__.setdefault(_name, _value)

def exported_globals():
    return {
        _name: next((getattr(_module, _name) for _module in _MODULES if hasattr(_module, _name)), None)
        for _name in _EXPORTED_NAMES
    }

def set_global(name, value):
    for _module in _MODULES:
        _module.__dict__[name] = value

__all__ = sorted(_EXPORTED_NAMES | set(_IMPLEMENTATIONS))
