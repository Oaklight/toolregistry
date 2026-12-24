from pathlib import Path
import sys
from typing import Any
from urllib.parse import urlparse

from ..._vendor.mcp import CallToolResult, Implementation, InitializeResult
from ..._vendor.mcp import MCPClient as _VendoredClient
from ..._vendor.mcp import Tool as ToolSpec
from ...transport.netpolicy import (
    PrivateAddressError,
    UnsafeAddressError,
    validate_outbound_url_async,
)

#: URL schemes that reach the network and therefore pass the address policy.
_URL_SCHEMES = ("http://", "https://")

#: Schemes the client recognises but does not implement.
_UNSUPPORTED_SCHEMES = ("ws://", "wss://")

#: Per-read timeout for HTTP transports; matches the former SDK setting.
_HTTP_IO_TIMEOUT = 300.0


class UnsupportedTransportError(ValueError):
    """Raised when an MCP source names a transport the client does not support."""


def _resolution_error(url: str) -> UnsafeAddressError:
    """Build a refusal for an unresolvable name without exposing DNS detail."""
    try:
        host = urlparse(url).hostname or "(unknown host)"
    except ValueError:
        host = "(unknown host)"
    return UnsafeAddressError(
        f"Refusing to contact '{host}': the host name could not be resolved."
    )


class MCPClient:
    """Thin async context manager around the vendored zerodep MCP client.

    Usage:
        async with MCPClient("http://localhost:8000/mcp") as client:
            tools = await client.list_tools()
            result = await client.call_tool("tool_name", {"arg": "value"})
    """

    def __init__(
        self,
        source: str | dict | Path,
        headers: dict[str, str] | None = None,
        allow_private_hosts: bool = False,
    ) -> None:
        """Initialize MCPClient.

        Args:
            source: Connection target. Can be:
                - HTTP(S) URL string for SSE or streamable-http transport
                - Dict with "command", "args", "env" keys for stdio transport
                - Path or string path to a .py/.js script for stdio transport
                ``ws://`` and ``wss://`` URLs are not supported and raise
                :class:`UnsupportedTransportError` on connect.
            headers: Optional HTTP headers to send with SSE or streamable-http
                requests (e.g. for authentication). Ignored for stdio.
            allow_private_hosts: Allow a URL transport to reach loopback,
                link-local or private addresses. The default refuses them
                before any connection is opened.
        """
        self._source = source
        self._headers = headers
        self._allow_private_hosts = allow_private_hosts
        self._client: _VendoredClient | None = None

    async def _build_client(self) -> _VendoredClient:
        """Create the vendored client for the source type.

        Every URL transport passes the outbound address policy before a
        connection is opened.  Redirects are disabled so a public endpoint
        cannot bounce a request to a private host.
        """
        src = self._source
        if isinstance(src, str) and src.startswith(_UNSUPPORTED_SCHEMES):
            raise UnsupportedTransportError(
                "WebSocket MCP transport (ws://, wss://) is not supported; "
                "use Streamable HTTP (http://) or SSE (a /sse URL) instead."
            )
        if isinstance(src, str) and src.startswith(_URL_SCHEMES):
            try:
                await validate_outbound_url_async(
                    src,
                    allow_private_hosts=self._allow_private_hosts,
                )
            except PrivateAddressError:
                # The policy already names the switch and omits the resolved
                # address; keep its type and ``addresses`` attribute.
                raise
            except UnsafeAddressError:
                # A resolution failure carries resolver text; replace it with
                # a message that exposes no lookup detail and does not suggest
                # the private-host switch, which cannot help a failed lookup.
                raise _resolution_error(src) from None
            kwargs: dict[str, Any] = {
                "headers": self._headers,
                "follow_redirects": False,
                "timeout": _HTTP_IO_TIMEOUT,
            }
            if urlparse(src).path.rstrip("/").endswith("/sse"):
                return _VendoredClient.from_sse(src, **kwargs)
            return _VendoredClient(src, **kwargs)
        command, args, env = _to_stdio_command(src)
        return _VendoredClient.from_stdio(command, args, env=env)

    async def __aenter__(self) -> "MCPClient":
        client = await self._build_client()
        await client.__aenter__()  # closes itself if the handshake fails
        self._client = client
        return self

    async def __aexit__(self, *exc):
        client, self._client = self._client, None
        if client is not None:
            await client.__aexit__(*exc)

    async def list_tools(self) -> list[ToolSpec]:
        """List available tools from the MCP server.

        Returns:
            List of ToolSpec objects describing available tools.
        """
        assert self._client is not None, (
            "MCPClient must be used as async context manager"
        )
        return await self._client.list_tools()

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        """Call a tool on the MCP server.

        Args:
            name: Name of the tool to call.
            arguments: Dictionary of arguments to pass to the tool.

        Returns:
            CallToolResult from the MCP server.
        """
        assert self._client is not None, (
            "MCPClient must be used as async context manager"
        )
        return await self._client.call_tool(name, arguments)

    @property
    def is_connected(self) -> bool:
        """Whether the client has an active session.

        Returns:
            True if connected with an active session, False otherwise.
        """
        return self._client is not None

    @property
    def session(self) -> _VendoredClient | None:
        """Access the underlying vendored client.

        Returns:
            The active client, or None if not connected.
        """
        return self._client

    @property
    def server_info(self) -> Implementation | None:
        """Access server information from the initialization result.

        Returns:
            Server info from the session, or None if not available.
        """
        return None if self._client is None else self._client.server_info

    @property
    def initialize_result(self) -> InitializeResult | None:
        """Access the full initialization result.

        Returns:
            The InitializeResult from the session, or None.
        """
        return None if self._client is None else self._client.initialize_result


def _to_stdio_command(
    src: str | dict | Path,
) -> tuple[str, list[str], dict[str, str] | None]:
    """Convert a source specification to ``(command, args, env)``.

    Args:
        src: Source specification. Can be:
            - Dict with "command" key (and optional "args", "env")
            - Path to a .py or .js script
            - String path to an executable

    Returns:
        The program, its arguments and the extra environment.

    A ``.py`` script runs under :data:`sys.executable`, the interpreter that
    imported ToolRegistry.  Using the ``python`` found on ``PATH`` can start
    the server in a different environment that does not have the server's
    dependencies, which surfaces only as ``Connection closed``.  Callers
    that need a specific interpreter can pass the dict form explicitly.
    """
    if isinstance(src, dict):
        return src["command"], list(src.get("args", [])), src.get("env")
    path = Path(src) if not isinstance(src, Path) else src
    if path.suffix == ".py":
        # sys.executable is empty in embedded interpreters and some frozen
        # launchers; fall back to the historical PATH lookup there.
        return sys.executable or "python", [str(path)], None
    if path.suffix == ".js":
        return "node", [str(path)], None
    return str(path), [], None
