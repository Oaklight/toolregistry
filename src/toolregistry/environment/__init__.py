"""Target-environment discovery, selection and registration.

This package owns the host side of V2: validating target discovery payloads
produced by ``executor._environment_discovery``, selecting ordinary callables
explicitly, reporting unsupported signatures before registration, computing
stable source/tool identities, and registering tools that execute through the
environment worker boundary.  It never imports target-environment modules in
the host process.
"""

from .discovery import (
    DiscoveredTool,
    DiscoveryDiagnostic,
    DiscoveryError,
    DiscoveryResult,
    DistributionInfo,
    build_discovery_payload,
    discover,
    parse_discovery_payload,
    select_tools,
)
from .identity import compute_source_id, compute_tool_id
from .registration import (
    EnvironmentRegistrationError,
    register_discovered_tools,
)

__all__ = [
    "DiscoveredTool",
    "DiscoveryDiagnostic",
    "DiscoveryError",
    "DiscoveryResult",
    "DistributionInfo",
    "EnvironmentRegistrationError",
    "build_discovery_payload",
    "compute_source_id",
    "compute_tool_id",
    "discover",
    "parse_discovery_payload",
    "register_discovered_tools",
    "select_tools",
]
