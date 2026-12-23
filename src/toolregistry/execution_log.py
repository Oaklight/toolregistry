"""Deprecated compatibility alias for :mod:`toolregistry.executor.execution_log`.

.. deprecated:: 0.22
   Import from :mod:`toolregistry.executor.execution_log` instead. This alias will be
   removed in release 0.23.
"""

import sys
import warnings
from importlib import import_module

warnings.warn(
    "toolregistry.execution_log is deprecated; import from "
    "toolregistry.executor.execution_log instead. The compatibility alias will be "
    "removed in 0.23.",
    DeprecationWarning,
    stacklevel=2,
)

_impl = import_module("toolregistry.executor.execution_log")
sys.modules[__name__] = _impl
