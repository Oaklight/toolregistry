"""Compatibility alias for :mod:`toolregistry.transport._netpolicy`."""

import sys
from importlib import import_module

_impl = import_module("toolregistry.transport._netpolicy")
sys.modules[__name__] = _impl
