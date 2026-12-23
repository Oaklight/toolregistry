"""Deprecated compatibility alias for :mod:`toolregistry.tools.parameter_models`.

.. deprecated:: 0.22
   Import from :mod:`toolregistry.tools.parameter_models` instead. This alias will be removed in
   release 0.23.
"""

import sys
import warnings
from importlib import import_module

warnings.warn(
    "toolregistry.parameter_models is deprecated; import from "
    "toolregistry.tools.parameter_models instead. The compatibility alias will be removed in 0.23.",
    DeprecationWarning,
    stacklevel=2,
)

_impl = import_module("toolregistry.tools.parameter_models")
sys.modules[__name__] = _impl
