"""Registration mixin for ToolRegistry."""

from __future__ import annotations

import dataclasses
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Any
from contextlib import AbstractContextManager
from collections.abc import Callable, Mapping

from ..events import ChangeEvent, ChangeEventType
from ..tools.names import NameSeparator
from ..tools.tool import Tool
from ..utils import normalize_tool_name
from .._internal.warnings import warn_at_user_frame
from .integration_registration import IntegrationRegistrationMixin

_MISSING = object()


def _detect_source(target: Any) -> str:
    """Auto-detect the registration source from *target*'s type.

    Returns:
        A source string: ``"native"``, ``"class"``, or ``"langchain"``.

    Raises:
        TypeError: When the type is ambiguous (str, dict, Path) and the
            caller must pass ``source=`` explicitly.
    """
    if isinstance(target, Tool):
        return "native"
    if isinstance(target, type):
        return "class"
    try:
        from langchain_core.tools import BaseTool as _LCBase

        if isinstance(target, _LCBase):
            return "langchain"
    except ImportError:
        pass
    if callable(target):
        return "native"
    if not isinstance(target, (str, dict, Path, int, float, bool, bytes, type(None))):
        return "class"
    raise TypeError(
        f"Cannot auto-detect registration source for {type(target).__name__!r}. "
        f"Pass source='mcp' or source='openapi' explicitly."
    )


def _validate_filter_kwargs(source: str, kwargs: dict[str, Any]) -> None:
    """Validate registration-time ``include`` / ``exclude`` arguments.

    Args:
        source: The resolved registration source.
        kwargs: Keyword arguments passed to ``register()`` /
            ``register_async()``.

    Raises:
        ValueError: If both ``include`` and ``exclude`` are given, or if a
            filter is passed to a source that does not support it.
    """
    include = kwargs.get("include")
    exclude = kwargs.get("exclude")
    if include is None and exclude is None:
        return
    if include is not None and exclude is not None:
        raise ValueError("include and exclude are mutually exclusive; pass only one.")
    if source not in ("mcp", "openapi", "langchain"):
        raise ValueError(
            f"include/exclude filters are not supported for source={source!r}; "
            "they apply to the 'mcp', 'openapi', and 'langchain' sources only."
        )


class RegistrationMixin(IntegrationRegistrationMixin):
    """Mixin providing tool registration methods."""

    # Type stubs for attributes/methods from other mixins
    _tools: dict[str, Tool]
    _sub_registries: set[str]
    _disabled: dict[str, str]  # Owned by EnableDisableMixin
    _overrides: dict[str, Tool]  # name -> displaced original tool
    _derive_output_schemas: bool  # Provided by ToolRegistry
    name_sep: NameSeparator  # Provided by ToolRegistry

    if TYPE_CHECKING:

        def _emit_change(self, event: ChangeEvent) -> None: ...

        def _mutation(self) -> AbstractContextManager[None]: ...

        def _run_post_register_hooks(self, tool_name: str, tool: Tool) -> None: ...

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._mcp_integrations: list = []
        self._openapi_integrations: list = []
        self._overrides: dict[str, Tool] = {}

    # ------------------------------------------------------------------ #
    #  Unified public API                                                 #
    # ------------------------------------------------------------------ #

    def register(
        self,
        target: Any = _MISSING,
        description: str | None = None,
        name: str | None = None,
        *,
        source: str | None = None,
        namespace: bool | str | None = None,
        method_name: str | None = None,
        allow_replace: bool = False,
        localns: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ):
        """Register a tool from any supported source.

        When *source* is ``None`` the source type is auto-detected from
        *target*:

        * ``Tool`` instance or callable → native registration
        * ``type`` → class registration (methods become tools)
        * LangChain ``BaseTool`` instance → LangChain integration
        * Other object instances → class registration (instance methods)
        * ``str``, ``dict``, ``Path`` → **cannot** be auto-detected; pass
          ``source='mcp'`` or ``source='openapi'`` explicitly.

        Args:
            target: The thing to register — a function, ``Tool``, class,
                instance, LangChain tool, MCP transport, or
                ``HttpClientConfig`` (for OpenAPI).
            source: Explicit source hint.  One of ``"native"``,
                ``"class"``, ``"mcp"``, ``"openapi"``, ``"langchain"``,
                or ``None`` for auto-detection.
            namespace: Namespace for the registered tools.
                ``None``/``False`` → no namespace.
                ``True`` → derive from the source.
                A string → use that string as the namespace.
            description: Description override (native source only).
            name: Name override (native source only).
            method_name: Original method name (native source only).
            allow_replace: When ``True``, replace a tool already registered
                under the same name without warning.  When ``False``
                (default), the existing tool is still replaced, but a
                ``UserWarning`` is emitted and a
                :attr:`~toolregistry.events.ChangeEventType.REPLACE`
                change event is sent.  The previous definition is
                discarded either way; the flag only acknowledges that.
            localns: Names visible only to the function that defined the
                annotations, typically ``locals()`` from that function.
                Forwarded to :meth:`Tool.from_function`.  Native source
                only.  When *target* is omitted and *localns* is given,
                ``register`` returns a decorator, so
                ``@registry.register(localns=locals())`` works; with both
                omitted it still raises ``TypeError``.  Only this
                synchronous method returns a decorator:
                :meth:`register_async` is a coroutine and must be awaited.
            **kwargs: Additional keyword arguments forwarded to the
                underlying integration (e.g. ``persistent``, ``headers``,
                ``allow_private_hosts``, ``traverse_mro``,
                ``constructor_kwargs``, ``openapi_spec``,
                ``spec_url``, ``include``, ``exclude``).
                ``include`` / ``exclude`` are accepted by the ``"mcp"``,
                ``"openapi"``, and ``"langchain"`` sources.  Each is a name,
                an ``fnmatch`` glob pattern, or a list of them, matched
                against the raw remote tool name (the MCP tool name or the
                OpenAPI ``operationId``), the post-namespace registered name
                (e.g. ``gh-list_issues``), and the snake_case form of each.
                A bare string is treated as a single pattern.  Matching is
                case-sensitive, and a normalized spelling can match more
                than one tool when two advertised names collide after
                normalization.  Only one of the two may be given.
                Filtered-out tools never reach the registry, so they stay
                invisible to discovery and the admin panel.  If a filter
                rejects every tool a source offers, a ``UserWarning`` is
                emitted.

        Raises:
            TypeError: If *target* is missing, or its type cannot be
                auto-detected and *source* is not given.
            ValueError: If *source* is not a recognised value, if both
                ``include`` and ``exclude`` are given, or if a filter is
                passed to a source that does not support it.

        Note:
            Callable instances (objects with ``__call__``) are registered
            as a single native tool.  To register all methods instead,
            pass ``source="class"`` explicitly.

            Repeated registration is only a replacement when the resulting
            ``Tool`` differs from the stored one.  Registering the same
            ``Tool`` object again — including with the same namespace, where
            namespace application makes a field-equal copy — emits neither a
            warning nor a ``REPLACE`` event.

        Examples:
            >>> registry.register(my_func)
            >>> registry.register(MyClass, source="class", namespace="math")
            >>> registry.register("http://localhost:8000", source="mcp")
        """
        if target is _MISSING and localns is not None:
            # ``@registry.register(localns=locals())``: the decorator's
            # arguments are evaluated before the function exists, so this
            # form has no target yet and returns the decorator instead.
            # ``register()`` with no arguments still raises, unchanged.
            def decorator(func: Any) -> Any:
                return self.register(
                    func,
                    description=description,
                    name=name,
                    source=source,
                    namespace=namespace,
                    method_name=method_name,
                    allow_replace=allow_replace,
                    localns=localns,
                    **kwargs,
                )

            return decorator

        target, resolved, ns = self._resolve_registration(
            target, source, namespace, "register", kwargs
        )

        if allow_replace:
            kwargs["allow_replace"] = True

        if resolved == "native":
            return self._register_native(
                target,
                description=description,
                name=name,
                namespace=ns,
                method_name=method_name,
                allow_replace=allow_replace,
                localns=localns,
            )
        elif resolved == "class":
            return self._register_class(target, namespace=ns, **kwargs)
        elif resolved == "mcp":
            return self._register_mcp(target, namespace=ns, **kwargs)
        elif resolved == "openapi":
            return self._register_openapi(target, namespace=ns, **kwargs)
        elif resolved == "langchain":
            return self._register_langchain(target, namespace=ns, **kwargs)
        else:
            raise ValueError(
                f"Unknown source: {resolved!r}. Supported values: "
                "'native', 'class', 'mcp', 'openapi', 'langchain'."
            )

    async def register_async(
        self,
        target: Any = _MISSING,
        description: str | None = None,
        name: str | None = None,
        *,
        source: str | None = None,
        namespace: bool | str | None = None,
        method_name: str | None = None,
        allow_replace: bool = False,
        localns: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ):
        """Async version of :meth:`register`.

        See :meth:`register` for full documentation.  Unlike the synchronous
        form, this coroutine never returns a decorator: calling it returns
        the awaitable, so ``@registry.register_async`` cannot take
        arguments.  *localns* is still forwarded for an awaited call:
        ``await registry.register_async(func, localns=locals())``.
        """
        target, resolved, ns = self._resolve_registration(
            target, source, namespace, "register_async", kwargs
        )

        if allow_replace:
            kwargs["allow_replace"] = True

        if resolved == "native":
            return self._register_native(
                target,
                description=description,
                name=name,
                namespace=ns,
                method_name=method_name,
                allow_replace=allow_replace,
                localns=localns,
            )
        elif resolved == "class":
            return await self._register_class_async(target, namespace=ns, **kwargs)
        elif resolved == "mcp":
            return await self._register_mcp_async(target, namespace=ns, **kwargs)
        elif resolved == "openapi":
            return await self._register_openapi_async(target, namespace=ns, **kwargs)
        elif resolved == "langchain":
            return await self._register_langchain_async(target, namespace=ns, **kwargs)
        else:
            raise ValueError(
                f"Unknown source: {resolved!r}. Supported values: "
                "'native', 'class', 'mcp', 'openapi', 'langchain'."
            )

    def _resolve_registration(
        self,
        target: Any,
        source: str | None,
        namespace: bool | str | None,
        method_name: str,
        kwargs: dict[str, Any],
    ) -> tuple[Any, str, bool | str]:
        """Validate args and resolve source + namespace for register/register_async."""
        if target is _MISSING:
            raise TypeError(f"{method_name}() missing required argument: 'target'")
        resolved = source or _detect_source(target)
        ns = _resolve_namespace_compat(_normalise_namespace(namespace), kwargs)
        _validate_filter_kwargs(resolved, kwargs)
        return target, resolved, ns

    # ------------------------------------------------------------------ #
    #  Private dispatch methods                                           #
    # ------------------------------------------------------------------ #

    def _register_native(
        self,
        tool_or_func: Callable | Tool | Any,
        description: str | None = None,
        name: str | None = None,
        namespace: bool | str | None = None,
        method_name: str | None = None,
        allow_replace: bool = False,
        localns: Mapping[str, Any] | None = None,
    ):
        """Register a single function or ``Tool`` instance.

        Args:
            tool_or_func: A ``Tool`` instance, callable, or class instance.
            description: Description override for a new ``Tool``.
            name: Name override for a new ``Tool``.
            namespace: Optional namespace prefix.
            method_name: Original method name, when registering a class
                method.
            allow_replace: Acknowledge replacing an existing tool under the
                same name without warning.
            localns: Names visible only to the function that defined the
                annotations; forwarded to ``Tool.from_function``.
        """
        if namespace is True:
            raise ValueError(
                "namespace=True is not supported for native function "
                "registration; pass a string namespace instead."
            )
        ns_str: str | None = namespace if isinstance(namespace, str) else None
        if ns_str:
            self._sub_registries.add(normalize_tool_name(ns_str))

        sep = self.name_sep

        if isinstance(tool_or_func, Tool):
            tool_or_func = tool_or_func.update_namespace(ns_str, force=True, sep=sep)
            registered_tool = tool_or_func
        else:
            registered_tool = Tool.from_function(
                tool_or_func,
                description=description,
                name=name,
                namespace=ns_str,
                method_name=method_name,
                sep=sep,
                localns=localns,
                derive_output_schema=self._derive_output_schemas,
            )
        registered_name = registered_tool.name

        existing = self._tools.get(registered_name)
        # Field equality, not identity: applying a namespace returns a
        # ``dataclasses.replace()`` copy, so re-registering the same ``Tool``
        # with the same namespace would otherwise look like a replacement.
        replaced = existing is not None and existing != registered_tool
        was_overridden = registered_name in self._overrides

        with self._mutation():
            self._tools[registered_name] = registered_tool

            # A plain registration onto an overridden name supersedes the
            # override: the newly registered tool is now the current
            # definition, so the displaced record (and its restore path) no
            # longer applies.
            self._overrides.pop(registered_name, None)

            self._run_post_register_hooks(registered_name, registered_tool)

            self._emit_change(
                ChangeEvent(
                    event_type=ChangeEventType.REGISTER,
                    tool_name=registered_name,
                )
            )

            if replaced:
                self._emit_change(
                    ChangeEvent(
                        event_type=ChangeEventType.REPLACE,
                        tool_name=registered_name,
                        metadata={"replaced_tool": existing},
                    )
                )

            # Emit the warning last.  When warnings are configured as errors
            # (e.g. ``-W error``), the exception must not skip the
            # post-register hook or the change events above: listeners would
            # otherwise be left with the old tool in their caches and no
            # event to correct it.
            if replaced and not allow_replace:
                replacement_warning = (
                    f"Tool {registered_name!r} was already registered; the "
                    "previous definition was discarded. Pass allow_replace=True "
                    "to acknowledge replacement."
                )
                if was_overridden:
                    replacement_warning += " The recorded override was also discarded."
                warn_at_user_frame(replacement_warning, UserWarning)

        return tool_or_func

    def _unregister(self, name: str) -> bool:
        """Remove a tool from the registry.

        Args:
            name: The registered name of the tool to remove.

        Returns:
            True if the tool was found and removed, False otherwise.
        """
        with self._mutation():
            tool = self._tools.pop(name, None)
            if tool is None:
                return False
            self._disabled.pop(name, None)
            self._overrides.pop(name, None)
            self._emit_change(
                ChangeEvent(
                    event_type=ChangeEventType.UNREGISTER,
                    tool_name=name,
                )
            )
        return True

    def _replace_tool(self, name: str, **updates: object) -> Tool:
        """Replace a registered tool with an updated copy.

        Creates a new ``Tool`` via ``dataclasses.replace()`` with the
        given field overrides and stores it back in the registry.

        Args:
            name: Registered tool name.
            **updates: Field-value pairs forwarded to
                ``dataclasses.replace()``.

        Returns:
            The newly created ``Tool`` instance.
        """
        assert "name" not in updates, (
            "_replace_tool cannot change 'name'; it would create a "
            "key/value mismatch in _tools"
        )
        old = self._tools[name]
        new_tool = dataclasses.replace(old, **updates)
        self._tools[name] = new_tool
        return new_tool

    def _replace_tool_metadata(self, name: str, **meta_updates: object) -> Tool:
        """Replace a registered tool's metadata with updated fields.

        Creates a new ``ToolMetadata`` via ``dataclasses.replace()`` with
        the given overrides, then replaces the ``Tool`` itself.

        Args:
            name: Registered tool name.
            **meta_updates: Field-value pairs forwarded to
                ``dataclasses.replace()`` on the tool's metadata.

        Returns:
            The newly created ``Tool`` instance.
        """
        old = self._tools[name]
        new_meta = dataclasses.replace(old.metadata, **meta_updates)
        new_tool = dataclasses.replace(old, metadata=new_meta)
        self._tools[name] = new_tool
        return new_tool

    # ------------------------------------------------------------------ #
    #  Tool override                                                      #
    # ------------------------------------------------------------------ #

    def override(
        self,
        name: str,
        tool: Tool | Callable,
        *,
        create: bool = False,
    ) -> Tool:
        """Replace a registered tool with a new implementation.

        The currently registered ``Tool`` under *name* is recorded in an
        internal ``_overrides`` map so it can be restored later with
        :meth:`restore_override`, and ``_tools[name]`` is swapped for *tool*.
        An :attr:`ChangeEventType.OVERRIDE` event is emitted.

        Args:
            name: Registered name of the tool to override.
            tool: Replacement ``Tool`` instance or plain callable.  A bare
                callable is converted with ``Tool.from_function`` using
                *name* as the tool name.
            create: When ``True``, register *tool* under *name* even when no
                tool is currently registered.  Defaults to ``False``.

        Returns:
            The replacement ``Tool`` now stored in the registry.

        Raises:
            KeyError: If *name* is not registered and *create* is ``False``.

        Note:
            - The registry key stays *name*; the replacement's own ``name``
              field is aligned to it.
            - Disabled state is preserved: overriding a disabled tool
              replaces its behaviour without re-enabling it.
            - A plain :meth:`register` onto an overridden name supersedes the
              override and drops the record, because the new tool becomes the
              current definition.
            - When *create* is ``True`` and nothing was registered, the tool
              is treated as new: post-register hooks run and a ``REGISTER``
              event is emitted alongside ``OVERRIDE``.  No displaced tool is
              recorded, so :meth:`restore_override` raises :class:`KeyError`
              for *name*.
            - Only the tool displaced by the *first* override is recorded;
              repeated overrides keep the original restorable.
        """
        existing = self._tools.get(name)
        created = existing is None
        if created and not create:
            raise KeyError(f"Tool not registered: {name}")

        new_tool = self._coerce_override_tool(name, tool)
        with self._mutation():
            if existing is not None and name not in self._overrides:
                self._overrides[name] = existing

            self._tools[name] = new_tool
            if created:
                self._run_post_register_hooks(name, new_tool)
                self._emit_change(
                    ChangeEvent(event_type=ChangeEventType.REGISTER, tool_name=name)
                )
            self._emit_change(
                ChangeEvent(event_type=ChangeEventType.OVERRIDE, tool_name=name)
            )
        return new_tool

    def restore_override(self, name: str) -> Tool:
        """Restore the tool displaced by :meth:`override`.

        Args:
            name: Name whose override should be reverted.

        Returns:
            The displaced ``Tool`` that is installed back under *name*.

        Raises:
            KeyError: If no override is recorded for *name*, or if no tool is
                currently registered under *name*.
        """
        displaced = self._overrides.get(name)
        if displaced is None:
            raise KeyError(f"No override recorded for: {name}")
        if name not in self._tools:
            # The name was renamed or removed underneath the override, so the
            # record can no longer be installed.  Drop it and refuse.
            del self._overrides[name]
            raise KeyError(
                f"Cannot restore override for {name!r}: no tool is registered "
                f"under that name."
            )
        del self._overrides[name]
        with self._mutation():
            self._tools[name] = displaced
            self._emit_change(
                ChangeEvent(
                    event_type=ChangeEventType.OVERRIDE,
                    tool_name=name,
                    metadata={"restored": True},
                )
            )
        return displaced

    def list_overrides(self) -> dict[str, Tool]:
        """Return the tools currently displaced by overrides.

        Returns:
            A copy of the ``{name: displaced_tool}`` mapping.  Mutating the
            returned dict does not affect the registry.
        """
        return dict(self._overrides)

    def _update_override_record(self, name: str, tool: Tool) -> None:
        """Re-record the displaced definition for an active override.

        Remote-source refreshes call this when the remote still serves
        *name*: the override keeps winning, but the recorded "what to restore"
        tool is updated to the current remote definition.  A later
        :meth:`restore_override` therefore reverts to what the remote serves
        now, not to a stale generation.

        Args:
            name: Registered name that is currently overridden.
            tool: The tool the remote source now serves for *name*.
        """
        if name in self._overrides:
            self._overrides[name] = tool

    def _reinstate_override(self, name: str, override_tool: Tool) -> bool:
        """Keep a local override in force after a bulk re-registration.

        :meth:`register` treats every incoming tool as the new definition and
        drops the override record, which is right for a single explicit
        registration.  A source that re-registers all of its tools on the
        operator's behalf must not discard an override the operator set, so the
        caller reinstates the replacement here and records the freshly
        registered tool as the definition :meth:`restore_override` returns.

        Args:
            name: Registered name that carried an override before the
                re-registration.
            override_tool: The replacement ``Tool`` that was in force.

        Returns:
            ``True`` when the override was reinstated; ``False`` when the source
            did not register *name* in this pass, so there is nothing to repair.
        """
        served = self._tools.get(name)
        if served is None or served is override_tool:
            return False
        self._overrides[name] = served
        self._tools[name] = override_tool
        # Listeners cache the ``Tool`` they were told about.  The REGISTER
        # event from the bulk registration pointed them at the source's
        # definition, so the reinstatement must be announced as an override;
        # otherwise a RouteTable (and every MCP/OpenAPI client built from it)
        # keeps serving the tool this call just replaced.
        self._emit_change(
            ChangeEvent(event_type=ChangeEventType.OVERRIDE, tool_name=name)
        )
        return True

    def _coerce_override_tool(self, name: str, tool: Tool | Callable) -> Tool:
        """Normalise an override target into a ``Tool`` keyed by *name*.

        The registry key is authoritative: the replacement's ``name`` is set to
        *name* exactly (``Tool.from_function`` would normalize the separator
        away and break the key/name invariant).  Namespace and method name are
        derived from the key so later namespace operations can rebuild it.
        """
        if isinstance(tool, Tool):
            base = tool
        else:
            base = Tool.from_function(
                tool,
                name=name,
                derive_output_schema=self._derive_output_schemas,
            )

        sep = self.name_sep
        if sep in name:
            namespace, method_name = name.split(sep, 1)
        else:
            namespace, method_name = None, name

        return dataclasses.replace(
            base,
            name=name,
            namespace=namespace,
            method_name=method_name,
        )


def _normalise_namespace(ns: bool | str | None) -> bool | str:
    """Map the unified namespace representation to the internal one."""
    if ns is None:
        return False
    return ns


def _resolve_namespace_compat(
    namespace: bool | str, kwargs: dict[str, Any]
) -> bool | str:
    """Handle deprecated ``with_namespace`` keyword argument.

    If the caller passed ``with_namespace=...`` via **kwargs, emit a
    deprecation warning and use that value instead of *namespace*.
    """
    if "with_namespace" in kwargs:
        warnings.warn(
            "with_namespace is deprecated, use namespace instead.",
            DeprecationWarning,
            stacklevel=3,
        )
        return kwargs.pop("with_namespace")
    return namespace


def _import_openapi_integration():
    try:
        from ..integrations.openapi import OpenAPIIntegration

        return OpenAPIIntegration
    except ImportError:
        raise ImportError(
            "OpenAPI integration requires the [openapi] extra. "
            "Install with: pip install toolregistry[openapi]"
        )


def _import_mcp_integration():
    try:
        from ..integrations.mcp import MCPIntegration

        return MCPIntegration
    except ImportError:
        raise ImportError(
            "MCP integration could not be imported; the MCP client is "
            "vendored and needs no extra. Reinstall toolregistry."
        )


def _import_langchain_integration():
    # The integration is structural and has no optional dependency, so this
    # import cannot fail on a missing extra.  Kept as a function so tests can
    # patch it.
    from ..integrations.langchain import LangChainIntegration

    return LangChainIntegration
