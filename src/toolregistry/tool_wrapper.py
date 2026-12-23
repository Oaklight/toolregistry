"""Deprecated compatibility alias for :mod:`toolregistry.tools.wrapper`.

.. deprecated:: 0.22
   Import from :mod:`toolregistry.tools.wrapper` instead. This alias will be removed in
   release 0.23.
"""

import sys
import warnings
from importlib import import_module

warnings.warn(
    "toolregistry.tool_wrapper is deprecated; import from "
    "toolregistry.tools.wrapper instead. The compatibility alias will be removed in 0.23.",
    DeprecationWarning,
    stacklevel=2,
)

_impl = import_module("toolregistry.tools.wrapper")
sys.modules[__name__] = _impl
