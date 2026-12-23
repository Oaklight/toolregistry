"""Deprecated compatibility alias for :mod:`toolregistry.tools.tool`.

.. deprecated:: 0.22
   Import from :mod:`toolregistry.tools.tool` instead. This alias will be removed in
   release 0.23.
"""

import sys
import warnings
from importlib import import_module

warnings.warn(
    "toolregistry.tool is deprecated; import from "
    "toolregistry.tools.tool instead. The compatibility alias will be removed in 0.23.",
    DeprecationWarning,
    stacklevel=2,
)

_impl = import_module("toolregistry.tools.tool")
sys.modules[__name__] = _impl
