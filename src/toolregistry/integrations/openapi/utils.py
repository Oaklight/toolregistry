"""Schema and URL helpers for OpenAPI integration.

Spec loading, fetching, and URL-safety checks live in
:mod:`toolregistry.integrations.openapi.spec_loader`.  This module keeps the
schema/URL helpers and re-exports the loader API and its patchable names so
existing imports and monkeypatches keep working.
"""

from typing import Any
from urllib.parse import urlparse

from ...transport.netpolicy import UnsafeAddressError, validate_outbound_url
from ..._vendor.httpclient import (
    AsyncClient as AsyncClient,
)
from ..._vendor.httpclient import (
    Client as Client,
)
from ...utils import redact_url_userinfo
from .spec_loader import (
    _REDIRECT_REFUSED_MESSAGE as _REDIRECT_REFUSED_MESSAGE,
)
from .spec_loader import (
    _SPEC_URL_SCHEMES as _SPEC_URL_SCHEMES,
)
from .spec_loader import (
    _check_depth as _check_depth,
)
from .spec_loader import (
    _declared_length as _declared_length,
)
from .spec_loader import (
    _parse_and_resolve as _parse_and_resolve,
)
from .spec_loader import (
    _parse_spec_content as _parse_spec_content,
)
from .spec_loader import (
    _positive as _positive,
)
from .spec_loader import (
    _probe_spec_url as _probe_spec_url,
)
from .spec_loader import (
    _read_body_capped as _read_body_capped,
)
from .spec_loader import (
    _read_spec_source as _read_spec_source,
)
from .spec_loader import (
    _too_large as _too_large,
)
from .spec_loader import (
    _validate_spec_url_shape as _validate_spec_url_shape,
)
from .spec_loader import (
    DEFAULT_MAX_SPEC_BYTES,
    DEFAULT_MAX_SPEC_DEPTH,
    SpecTooDeepError,
    SpecTooLargeError,
    determine_urls,
    load_openapi_spec,
    load_openapi_spec_async,
    load_openapi_spec_conditional,
    load_openapi_spec_conditional_async,
    validate_spec_url,
    validate_spec_url_async,
)

__all__ = [
    "DEFAULT_MAX_SPEC_BYTES",
    "DEFAULT_MAX_SPEC_DEPTH",
    "SpecTooDeepError",
    "SpecTooLargeError",
    "check_spec_servers",
    "determine_urls",
    "extract_base_url_from_specs",
    "first_server_url",
    "load_openapi_spec",
    "load_openapi_spec_async",
    "load_openapi_spec_conditional",
    "load_openapi_spec_conditional_async",
    "redact_url_userinfo",
    "validate_spec_url",
    "validate_spec_url_async",
]


def first_server_url(openapi_spec: dict[str, Any]) -> str | None:
    """Return ``servers[0].url`` when it is an HTTP(S) URL, unchecked.

    This only reads the entry that a caller may dial.  Whoever adopts the
    value must validate it against the outbound address policy first; the
    helper exists so a stored base URL can be derived without resolving
    entries that will never be requested.

    Args:
        openapi_spec: The parsed OpenAPI specification.

    Returns:
        The first server URL without a trailing slash, or ``None`` when the
        document names no server or the entry is not an HTTP(S) URL.
    """
    servers = openapi_spec.get("servers", [])
    if not servers:
        return None
    server_url = servers[0].get("url", "").strip()
    parsed_url = urlparse(server_url)
    if parsed_url.scheme not in _SPEC_URL_SCHEMES or not parsed_url.netloc:
        return None
    return server_url.rstrip("/")


def extract_base_url_from_specs(
    openapi_spec: dict[str, Any],
    *,
    allow_private_hosts: bool = False,
) -> str | None:
    """Extract and validate the base URL from the 'servers' field.

    Every HTTP(S) entry in ``servers`` is checked against the outbound
    address policy, not only the entry that is returned: a document must not
    carry a private address that a later step could pick up.  Entries that
    use OpenAPI server variables (``https://{region}.example.com``) are
    skipped, because they cannot be resolved before substitution.

    Args:
        openapi_spec: The parsed OpenAPI specification.
        allow_private_hosts: Accept a server URL that resolves to a loopback,
            link-local or private address.  Defaults to ``False``.

    Returns:
        The validated base API URL from ``servers[0]``, or ``None`` when the
        first entry is not an HTTP(S) URL or any entry is refused.
    """
    server_url = first_server_url(openapi_spec)
    if server_url is None:
        return None

    try:
        check_spec_servers(openapi_spec, allow_private_hosts=allow_private_hosts)
    except UnsafeAddressError:
        return None

    return server_url


def check_spec_servers(
    openapi_spec: dict[str, Any],
    *,
    allow_private_hosts: bool = False,
) -> None:
    """Refuse a ``servers`` entry that the outbound policy does not allow.

    Every HTTP(S) entry is checked, not only the one a caller returns: a
    document must not carry a private address that a later step could pick
    up.  Entries that use OpenAPI server variables
    (``https://{region}.example.com``) are skipped, because they cannot be
    resolved before substitution.

    Args:
        openapi_spec: The parsed OpenAPI specification.
        allow_private_hosts: Accept an entry that resolves to a loopback,
            link-local or private address.  Defaults to ``False``.

    Raises:
        UnsafeAddressError: If any HTTP(S) entry names a host the policy
            refuses.
    """
    for server in openapi_spec.get("servers", []) or []:
        if not isinstance(server, dict):
            continue
        candidate = server.get("url")
        if not isinstance(candidate, str):
            continue
        candidate = candidate.strip()
        if "{" in candidate or "}" in candidate:
            continue
        candidate_parsed = urlparse(candidate)
        if (
            candidate_parsed.scheme not in _SPEC_URL_SCHEMES
            or not candidate_parsed.netloc
        ):
            continue
        validate_outbound_url(
            candidate,
            allow_private_hosts=allow_private_hosts,
        )
