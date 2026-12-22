"""Integration-specific registration mixin for ToolRegistry."""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from ..events import ChangeEvent, ChangeEventType, RefreshResult
from ..utils import HttpClientConfig

if TYPE_CHECKING:
    from ..integrations.openapi.integration import OpenAPIIntegration
    from ..tool_registry import ToolRegistry

try:
    from langchain_core.tools import BaseTool as LCBaseTool
except ImportError:
    pass


def _pop_filter_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Pop ``include`` / ``exclude`` from *kwargs*, dropping unset values.

    Only forwards a filter when the caller actually passed one, so the
    integration call signature is unchanged for the common unfiltered case.

    Args:
        kwargs: Keyword arguments forwarded to an integration dispatch method.

    Returns:
        A dict containing ``include`` and/or ``exclude``, possibly empty.
    """
    include = kwargs.pop("include", None)
    exclude = kwargs.pop("exclude", None)
    filter_kwargs: dict[str, Any] = {}
    if include is not None:
        filter_kwargs["include"] = include
    if exclude is not None:
        filter_kwargs["exclude"] = exclude
    return filter_kwargs


def _forward_allow_replace(allow_replace: bool) -> dict[str, bool]:
    """Return the ``allow_replace`` kwarg only when it is set.

    Keeping the default out of the forwarded call preserves the existing
    integration signatures for callers that do not opt in.

    Args:
        allow_replace: Whether the caller acknowledged replacement.

    Returns:
        ``{"allow_replace": True}`` when set, otherwise an empty dict.
    """
    return {"allow_replace": True} if allow_replace else {}


def _import_openapi_integration():
    """Import the OpenAPI integration through the registration module.

    The implementation stays in :mod:`toolregistry._mixins.registration` so
    existing monkeypatch targets on that module keep working.
    """
    from . import registration

    return registration._import_openapi_integration()


def _import_mcp_integration():
    """Import the MCP integration through the registration module.

    The implementation stays in :mod:`toolregistry._mixins.registration` so
    existing monkeypatch targets on that module keep working.
    """
    from . import registration

    return registration._import_mcp_integration()


def _import_langchain_integration():
    """Import the LangChain integration through the registration module.

    The implementation stays in :mod:`toolregistry._mixins.registration` so
    existing monkeypatch targets on that module keep working.
    """
    from . import registration

    return registration._import_langchain_integration()


class IntegrationRegistrationMixin:
    """Mixin providing integration-specific registration methods."""

    # Type stubs for attributes/methods from other mixins
    _mcp_integrations: list
    _openapi_integrations: list

    if TYPE_CHECKING:

        def register(self, target: Any, **kwargs: Any) -> Any: ...

        async def register_async(self, target: Any, **kwargs: Any) -> Any: ...

        def _emit_change(self, event: ChangeEvent) -> None: ...

    def _register_class(self, cls_or_instance, *, namespace, **kwargs):
        traverse_mro = kwargs.pop("traverse_mro", True)
        constructor_kwargs = kwargs.pop("constructor_kwargs", None)
        replace_kwargs = _forward_allow_replace(kwargs.pop("allow_replace", False))
        from ..integrations.native import ClassToolIntegration

        hub = ClassToolIntegration(
            cast("ToolRegistry", self), traverse_mro=traverse_mro
        )
        return hub.register_class_methods(
            cls_or_instance, namespace, constructor_kwargs, **replace_kwargs
        )

    async def _register_class_async(self, cls_or_instance, *, namespace, **kwargs):
        traverse_mro = kwargs.pop("traverse_mro", True)
        constructor_kwargs = kwargs.pop("constructor_kwargs", None)
        replace_kwargs = _forward_allow_replace(kwargs.pop("allow_replace", False))
        from ..integrations.native import ClassToolIntegration

        hub = ClassToolIntegration(
            cast("ToolRegistry", self), traverse_mro=traverse_mro
        )
        return await hub.register_class_methods_async(
            cls_or_instance, namespace, constructor_kwargs, **replace_kwargs
        )

    def _register_mcp(self, transport, *, namespace, **kwargs):
        persistent = kwargs.pop("persistent", True)
        headers = kwargs.pop("headers", None)
        allow_private_hosts = kwargs.pop("allow_private_hosts", False)
        filter_kwargs = _pop_filter_kwargs(kwargs)
        replace_kwargs = _forward_allow_replace(kwargs.pop("allow_replace", False))
        MCPIntegration = _import_mcp_integration()
        mcp = MCPIntegration(cast("ToolRegistry", self))
        mcp.register_mcp_tools(
            transport,
            namespace,
            persistent,
            headers=headers,
            allow_private_hosts=allow_private_hosts,
            **filter_kwargs,
            **replace_kwargs,
        )
        if mcp not in self._mcp_integrations:
            self._mcp_integrations.append(mcp)

    async def _register_mcp_async(self, transport, *, namespace, **kwargs):
        persistent = kwargs.pop("persistent", True)
        headers = kwargs.pop("headers", None)
        allow_private_hosts = kwargs.pop("allow_private_hosts", False)
        filter_kwargs = _pop_filter_kwargs(kwargs)
        replace_kwargs = _forward_allow_replace(kwargs.pop("allow_replace", False))
        MCPIntegration = _import_mcp_integration()
        mcp = MCPIntegration(cast("ToolRegistry", self))
        await mcp.register_mcp_tools_async(
            transport,
            namespace,
            persistent,
            headers=headers,
            allow_private_hosts=allow_private_hosts,
            **filter_kwargs,
            **replace_kwargs,
        )
        if mcp not in self._mcp_integrations:
            self._mcp_integrations.append(mcp)

    def _register_openapi(self, client, *, namespace, **kwargs):
        openapi_spec = kwargs.pop("openapi_spec", None)
        if openapi_spec is None:
            raise TypeError(
                "source='openapi' requires an openapi_spec=... keyword argument."
            )
        persistent = kwargs.pop("persistent", True)
        spec_url = kwargs.pop("spec_url", None)
        filter_kwargs = _pop_filter_kwargs(kwargs)
        replace_kwargs = _forward_allow_replace(kwargs.pop("allow_replace", False))
        OpenAPIIntegration = _import_openapi_integration()
        openapi = OpenAPIIntegration(cast("ToolRegistry", self))
        openapi.register_openapi_tools(
            client,
            openapi_spec,
            namespace,
            persistent,
            spec_url=spec_url,
            **filter_kwargs,
            **replace_kwargs,
        )
        if openapi not in self._openapi_integrations:
            self._openapi_integrations.append(openapi)

    async def _register_openapi_async(self, client, *, namespace, **kwargs):
        openapi_spec = kwargs.pop("openapi_spec", None)
        if openapi_spec is None:
            raise TypeError(
                "source='openapi' requires an openapi_spec=... keyword argument."
            )
        persistent = kwargs.pop("persistent", True)
        spec_url = kwargs.pop("spec_url", None)
        filter_kwargs = _pop_filter_kwargs(kwargs)
        replace_kwargs = _forward_allow_replace(kwargs.pop("allow_replace", False))
        OpenAPIIntegration = _import_openapi_integration()
        openapi = OpenAPIIntegration(cast("ToolRegistry", self))
        await openapi.register_openapi_tools_async(
            client,
            openapi_spec,
            namespace,
            persistent,
            spec_url=spec_url,
            **filter_kwargs,
            **replace_kwargs,
        )
        if openapi not in self._openapi_integrations:
            self._openapi_integrations.append(openapi)

    def _register_langchain(self, langchain_tool, *, namespace, **kwargs):
        filter_kwargs = _pop_filter_kwargs(kwargs)
        replace_kwargs = _forward_allow_replace(kwargs.pop("allow_replace", False))
        LangChainIntegration = _import_langchain_integration()
        langchain = LangChainIntegration(cast("ToolRegistry", self))
        return langchain.register_langchain_tools(
            langchain_tool, namespace, **filter_kwargs, **replace_kwargs
        )

    async def _register_langchain_async(self, langchain_tool, *, namespace, **kwargs):
        filter_kwargs = _pop_filter_kwargs(kwargs)
        replace_kwargs = _forward_allow_replace(kwargs.pop("allow_replace", False))
        LangChainIntegration = _import_langchain_integration()
        langchain = LangChainIntegration(cast("ToolRegistry", self))
        return await langchain.register_langchain_tools_async(
            langchain_tool, namespace, **filter_kwargs, **replace_kwargs
        )

    # ------------------------------------------------------------------ #
    #  Deprecated aliases                                                 #
    # ------------------------------------------------------------------ #

    def register_from_mcp(
        self,
        transport: str | dict[str, Any] | Path,
        namespace: bool | str = False,
        persistent: bool = True,
        headers: dict[str, str] | None = None,
        **kwargs,
    ):
        """Deprecated: use ``register(transport, source='mcp')`` instead."""
        warnings.warn(
            "register_from_mcp() is deprecated, use "
            "register(transport, source='mcp', ...) instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        self.register(
            transport,
            source="mcp",
            namespace=namespace,
            persistent=persistent,
            headers=headers,
            **kwargs,
        )

    async def register_from_mcp_async(
        self,
        transport: str | dict[str, Any] | Path,
        namespace: bool | str = False,
        persistent: bool = True,
        headers: dict[str, str] | None = None,
        **kwargs,
    ):
        """Deprecated: use ``register_async(transport, source='mcp')`` instead."""
        warnings.warn(
            "register_from_mcp_async() is deprecated, use "
            "register_async(transport, source='mcp', ...) instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        await self.register_async(
            transport,
            source="mcp",
            namespace=namespace,
            persistent=persistent,
            headers=headers,
            **kwargs,
        )

    def register_from_openapi(
        self,
        client: HttpClientConfig,
        openapi_spec: dict[str, Any],
        namespace: bool | str = False,
        persistent: bool = True,
        spec_url: str | None = None,
        **kwargs,
    ):
        """Deprecated: use ``register(client, source='openapi', openapi_spec=...)`` instead."""
        warnings.warn(
            "register_from_openapi() is deprecated, use "
            "register(client, source='openapi', openapi_spec=...) instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        self.register(
            client,
            source="openapi",
            namespace=namespace,
            openapi_spec=openapi_spec,
            persistent=persistent,
            spec_url=spec_url,
            **kwargs,
        )

    async def register_from_openapi_async(
        self,
        client: HttpClientConfig,
        openapi_spec: dict[str, Any],
        namespace: bool | str = False,
        persistent: bool = True,
        spec_url: str | None = None,
        **kwargs,
    ):
        """Deprecated: use ``register_async(client, source='openapi', openapi_spec=...)`` instead."""
        warnings.warn(
            "register_from_openapi_async() is deprecated, use "
            "register_async(client, source='openapi', openapi_spec=...) instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        await self.register_async(
            client,
            source="openapi",
            namespace=namespace,
            openapi_spec=openapi_spec,
            persistent=persistent,
            spec_url=spec_url,
            **kwargs,
        )

    def register_from_langchain(
        self,
        langchain_tool: LCBaseTool,
        namespace: bool | str = False,
        **kwargs,
    ):
        """Deprecated: use ``register(langchain_tool, source='langchain')`` instead."""
        warnings.warn(
            "register_from_langchain() is deprecated, use "
            "register(langchain_tool, source='langchain', ...) instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        self.register(
            langchain_tool,
            source="langchain",
            namespace=namespace,
            **kwargs,
        )

    async def register_from_langchain_async(
        self,
        langchain_tool: LCBaseTool,
        namespace: bool | str = False,
        **kwargs,
    ):
        """Deprecated: use ``register_async(langchain_tool, source='langchain')`` instead."""
        warnings.warn(
            "register_from_langchain_async() is deprecated, use "
            "register_async(langchain_tool, source='langchain', ...) instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        await self.register_async(
            langchain_tool,
            source="langchain",
            namespace=namespace,
            **kwargs,
        )

    def register_from_class(
        self,
        cls: type | object,
        namespace: bool | str = False,
        traverse_mro: bool = True,
        constructor_kwargs: dict | None = None,
        **kwargs,
    ):
        """Deprecated: use ``register(cls, source='class')`` instead."""
        warnings.warn(
            "register_from_class() is deprecated, use "
            "register(cls, source='class', ...) instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        self.register(
            cls,
            source="class",
            namespace=namespace,
            traverse_mro=traverse_mro,
            constructor_kwargs=constructor_kwargs,
            **kwargs,
        )

    async def register_from_class_async(
        self,
        cls: type | object,
        namespace: bool | str = False,
        traverse_mro: bool = True,
        constructor_kwargs: dict | None = None,
        **kwargs,
    ):
        """Deprecated: use ``register_async(cls, source='class')`` instead."""
        warnings.warn(
            "register_from_class_async() is deprecated, use "
            "register_async(cls, source='class', ...) instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        await self.register_async(
            cls,
            source="class",
            namespace=namespace,
            traverse_mro=traverse_mro,
            constructor_kwargs=constructor_kwargs,
            **kwargs,
        )

    # ---- Integrations ----

    @property
    def openapi_integrations(self) -> tuple[OpenAPIIntegration, ...]:
        """Read-only view of the registered OpenAPI integrations.

        One integration is appended per ``register(..., source="openapi")``
        call, and per direct ``register_openapi_tools*`` call, in creation
        order.  The last element is therefore the most recently created
        integration, which is the one that owns the newest spec URL and
        ETag.

        The tuple is an immutable snapshot: adding an integration later does
        not change a tuple already returned.  The integration objects are
        live, so refreshing one affects the registry.

        Returns:
            The registered OpenAPI integrations, oldest first.
        """
        return tuple(self._openapi_integrations)

    # ---- Refresh ----

    def refresh_from_openapi(
        self,
        index: int = 0,
        *,
        openapi_spec: dict[str, Any] | None = None,
    ) -> RefreshResult:
        """Re-fetch the OpenAPI spec for an integration and update tools.

        Args:
            index: Index into the list of registered OpenAPI integrations
                (in the order they were registered).  Defaults to 0.
            openapi_spec: Optional pre-parsed spec dict.  When ``None``,
                the spec is re-fetched from the stored URL (with ETag).

        Returns:
            A :class:`RefreshResult` describing what changed.
        """
        if index >= len(self._openapi_integrations):
            raise IndexError(
                f"No OpenAPI integration at index {index} "
                f"({len(self._openapi_integrations)} registered)."
            )
        return self._openapi_integrations[index].refresh(openapi_spec)

    async def refresh_from_openapi_async(
        self,
        index: int = 0,
        *,
        openapi_spec: dict[str, Any] | None = None,
    ) -> RefreshResult:
        """Async version of :meth:`refresh_from_openapi`."""
        if index >= len(self._openapi_integrations):
            raise IndexError(
                f"No OpenAPI integration at index {index} "
                f"({len(self._openapi_integrations)} registered)."
            )
        return await self._openapi_integrations[index].refresh_async(openapi_spec)

    def refresh_from_mcp(self, index: int = 0) -> RefreshResult:
        """Re-list tools from an MCP server and update the registry.

        Args:
            index: Index into the list of registered MCP integrations
                (in the order they were registered).  Defaults to 0.

        Returns:
            A :class:`RefreshResult` describing what changed.
        """
        if index >= len(self._mcp_integrations):
            raise IndexError(
                f"No MCP integration at index {index} "
                f"({len(self._mcp_integrations)} registered)."
            )
        return self._mcp_integrations[index].refresh()

    async def refresh_from_mcp_async(self, index: int = 0) -> RefreshResult:
        """Async version of :meth:`refresh_from_mcp`."""
        if index >= len(self._mcp_integrations):
            raise IndexError(
                f"No MCP integration at index {index} "
                f"({len(self._mcp_integrations)} registered)."
            )
        return await self._mcp_integrations[index].refresh_async()

    def refresh_all(self) -> list[RefreshResult]:
        """Refresh all registered remote sources (OpenAPI and MCP).

        Returns:
            A list of :class:`RefreshResult`, one per integration.
        """
        results: list[RefreshResult] = []
        for integration in self._openapi_integrations:
            results.append(integration.refresh())
        for integration in self._mcp_integrations:
            results.append(integration.refresh())
        if results:
            self._emit_change(ChangeEvent(event_type=ChangeEventType.REFRESH_ALL))
        return results

    async def refresh_all_async(self) -> list[RefreshResult]:
        """Async version of :meth:`refresh_all`."""
        results: list[RefreshResult] = []
        for integration in self._openapi_integrations:
            results.append(await integration.refresh_async())
        for integration in self._mcp_integrations:
            results.append(await integration.refresh_async())
        if results:
            self._emit_change(ChangeEvent(event_type=ChangeEventType.REFRESH_ALL))
        return results
