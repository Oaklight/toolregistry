"""Target-environment discovery, selection and registration.

This package owns the host side of V2: validating target discovery payloads
produced by ``executor._environment_discovery``, selecting ordinary callables
explicitly, reporting unsupported signatures before registration, computing
stable source/tool identities, and registering tools that execute through the
environment worker boundary.  It never imports target-environment modules in
the host process.
"""

from ..executor._environment_worker import (
    DEFAULT_REQUIRED_CAPABILITIES,
    MAX_FRAME_BYTES,
    PROTOCOL_VERSION,
    EnvironmentAffinityLost,
    EnvironmentCallError,
    EnvironmentError,
    EnvironmentExecutionHandle,
    EnvironmentHandshakeError,
    EnvironmentProtocolError,
    EnvironmentQueueFull,
    EnvironmentTarget,
    EnvironmentUnknownOutcome,
    EnvironmentValueError,
    EnvironmentWorker,
    EnvironmentWorkerLost,
)
from .binding import (
    EnvironmentToolBinding,
    environment_binding_for_tool,
    remove_environment_group,
    retire_environment_generation,
    unregister_environment_tools,
)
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
    "DEFAULT_REQUIRED_CAPABILITIES",
    "MAX_FRAME_BYTES",
    "PROTOCOL_VERSION",
    "DiscoveredTool",
    "DiscoveryDiagnostic",
    "DiscoveryError",
    "DiscoveryResult",
    "DistributionInfo",
    "EnvironmentAffinityLost",
    "EnvironmentCallError",
    "EnvironmentError",
    "EnvironmentExecutionHandle",
    "EnvironmentHandshakeError",
    "EnvironmentProtocolError",
    "EnvironmentQueueFull",
    "EnvironmentRegistrationError",
    "EnvironmentTarget",
    "EnvironmentToolBinding",
    "EnvironmentUnknownOutcome",
    "EnvironmentValueError",
    "EnvironmentWorker",
    "EnvironmentWorkerLost",
    "build_discovery_payload",
    "compute_source_id",
    "compute_tool_id",
    "discover",
    "environment_binding_for_tool",
    "parse_discovery_payload",
    "register_discovered_tools",
    "remove_environment_group",
    "retire_environment_generation",
    "select_tools",
    "unregister_environment_tools",
]
