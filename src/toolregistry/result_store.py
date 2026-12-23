"""Deprecated compatibility alias for :mod:`toolregistry.executor.result_store`.

.. deprecated:: 0.22
   Import from :mod:`toolregistry.executor.result_store` instead. This alias will be
   removed in release 0.23.
"""

import sys
import warnings
from importlib import import_module

warnings.warn(
    "toolregistry.result_store is deprecated; import from "
    "toolregistry.executor.result_store instead. The compatibility alias will be "
    "removed in 0.23.",
    DeprecationWarning,
    stacklevel=2,
)

_impl = import_module("toolregistry.executor.result_store")
sys.modules[__name__] = _impl
