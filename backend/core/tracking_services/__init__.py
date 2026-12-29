# ruff: noqa F401,F403,F405,F722,F811
import inspect
from . import _shared
from . import browse
from . import delivery
from . import preferences_activity
from . import profile
from . import social_people
from . import title
from . import writes

MODULES = (_shared, browse, delivery, preferences_activity, profile, social_people, title, writes)
_SHARED = _shared

# Make every module see all symbols after import, including cross-module helpers.
for _module in MODULES:
    for _source in MODULES:
        for _name, _value in vars(_source).items():
            if not _name.startswith("__"):
                _module.__dict__.setdefault(_name, _value)
                _SHARED.__dict__.setdefault(_name, _value)

_IMPLEMENTATIONS = {}
_EXPORTED_NAMES = set()
for _module in MODULES:
    for _name, _value in vars(_module).items():
        if _name.startswith("__"):
            continue
        _EXPORTED_NAMES.add(_name)
        if inspect.isfunction(_value) and getattr(_value, "__module__", None) == _module.__name__:
            _IMPLEMENTATIONS[_name] = _value

FUNCTION_MODULES = {}
for _name, _implementation in _IMPLEMENTATIONS.items():
    FUNCTION_MODULES[_name] = inspect.getmodule(_implementation)

def exported_globals():
    return {_name: next((getattr(_m, _name) for _m in MODULES if hasattr(_m, _name)), None) for _name in _EXPORTED_NAMES}

def set_global(name, value):
    for _module in MODULES:
        setattr(_module, name, value)

__all__ = sorted(_EXPORTED_NAMES)
