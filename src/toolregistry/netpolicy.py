"""Deprecated compatibility alias for :mod:`toolregistry.transport._netpolicy`.

.. deprecated:: 0.22
   Import from :mod:`toolregistry.transport.netpolicy` instead. This alias will be removed in
   release 0.23.
"""

import sys
import warnings
from importlib import import_module

warnings.warn(
    "toolregistry.netpolicy is deprecated; import from "
    "toolregistry.transport.netpolicy instead. The compatibility alias will be removed in 0.23.",
    DeprecationWarning,
    stacklevel=2,
)

_impl = import_module("toolregistry.transport._netpolicy")
sys.modules[__name__] = _impl
