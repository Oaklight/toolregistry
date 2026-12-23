"""Deprecated compatibility alias for :mod:`toolregistry.tools.schema_diff`.

.. deprecated:: 0.22
   Import from :mod:`toolregistry.tools.schema_diff` instead. This alias will be removed in
   release 0.23.
"""

import sys
import warnings
from importlib import import_module

warnings.warn(
    "toolregistry.schema_diff is deprecated; import from "
    "toolregistry.tools.schema_diff instead. The compatibility alias will be removed in 0.23.",
    DeprecationWarning,
    stacklevel=2,
)

_impl = import_module("toolregistry.tools.schema_diff")
sys.modules[__name__] = _impl
