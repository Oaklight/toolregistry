import json
import random
import string
import threading
import warnings
from typing import TYPE_CHECKING, Any, Literal
from collections.abc import Callable

from .executor import (
    InlineBackend as InlineBackend,
    ProcessPoolBackend as ProcessPoolBackend,
    ThreadBackend as ThreadBackend,
)
from .executor.engine import ExecutionEngine
from .tools.tool import ToolTag

if TYPE_CHECKING:
    from .tools.tool import Tool
from .llm.truncation import (
    CHARS_PER_TOKEN as CHARS_PER_TOKEN,
    CONTENT_BLOCK_MARKER_RESERVE as CONTENT_BLOCK_MARKER_RESERVE,
    DEFAULT_MAX_RESULT_SIZE,
    DEFAULT_READ_RESULT_LIMIT,
    DEFAULT_RESULT_IDLE_TTL_SECONDS,
    DEFAULT_RESULT_QUOTA_BYTES,
    DEFAULT_RESULT_SCOPE_POLICY,
    DEFAULT_RESULT_TTL_SECONDS,
    ResultScope,
    ResultScopePolicy,
    ResultStore,
    current_result_scope,
    result_scope_var,
    truncate_result as truncate_result,
    truncation_notice as truncation_notice,
)
from .llm.content_blocks import is_content_block_list as is_content_block_list
from .permissions import (
    PermissionResult as PermissionResult,
)
from .llm.tool_calls import (
    API_FORMATS,
    ErrorResult as ErrorResult,
    ResultList as ResultList,
    ToolCallResult as ToolCallResult,
    build_assistant_messages as build_assistant_messages,
    build_tool_result_messages as build_tool_result_messages,
    convert_tool_calls as convert_tool_calls,
)

from .utils import encode_tool_result as encode_tool_result
from .events import ChangeEvent as ChangeEvent, ChangeEventType as ChangeEventType
from .llm.discovery import (
    TOOL_CALL_DEFERRED_NAME as TOOL_CALL_DEFERRED_NAME,
    TOOL_DISCOVERY_NAME as TOOL_DISCOVERY_NAME,
    BASE_CALL_DEFERRED_DESCRIPTION as BASE_CALL_DEFERRED_DESCRIPTION,
    ToolDiscoveryTool as ToolDiscoveryTool,
    _BASE_DISCOVERY_DESCRIPTION as _BASE_DISCOVERY_DESCRIPTION,
)
from .runtimes._ptc_controller import PtcController

from ._mixins import (
    AdminMixin,
    BatchExecutionMixin,
    ChangeCallbackMixin,
    DiscoveryMixin,
    EnableDisableMixin,
    ExecutionLoggingMixin,
    ExecutionMixin,
    NamespaceMixin,
    PermissionsMixin,
    RegistrationMixin,
    SkillsMixin,
)
from ._mixins.discovery import (
    _DISCOVERY_SYNC_EVENTS as _DISCOVERY_SYNC_EVENTS,
    _warn_if_discovery_options_differ as _warn_if_discovery_options_differ,
)
from ._mixins.execution import _ToolError as _ToolError


class ToolRegistry(
    AdminMixin,
    ExecutionLoggingMixin,
    PermissionsMixin,
    RegistrationMixin,
    SkillsMixin,
    EnableDisableMixin,
    NamespaceMixin,
    ChangeCallbackMixin,
    DiscoveryMixin,
    ExecutionMixin,
    BatchExecutionMixin,
):
    """Central registry for managing tools (functions) and their metadata.

    This class provides functionality to register, manage, and execute tools,
    as well as to interface with MCP servers, OpenAPI endpoints, and generate tool schemas.

    Attributes:
        name (str): The name of the tool registry.

    Notes:
        Private attributes are used internally to manage registered tools and
        sub-registries. These attributes are not intended for external use.
    """

    # ============== dunder methods ==============
    def __init__(
        self,
        name: str | None = None,
        *,
        default_max_result_size: int | None = DEFAULT_MAX_RESULT_SIZE,
        default_max_result_tokens: int | None = None,
        persist_large_results: bool = False,
        result_store: ResultStore | None = None,
        result_ttl_seconds: float = DEFAULT_RESULT_TTL_SECONDS,
        result_idle_ttl_seconds: float | None = DEFAULT_RESULT_IDLE_TTL_SECONDS,
        result_quota_bytes: int = DEFAULT_RESULT_QUOTA_BYTES,
        result_scope_policy: ResultScopePolicy = DEFAULT_RESULT_SCOPE_POLICY,
        result_scope_provider: Callable[[], ResultScope | None] | None = None,
        think_augment: bool = False,
        tool_discovery: bool = False,
        name_sep: Literal["-", "."] = "-",
        derive_output_schemas: bool = False,
        engine: ExecutionEngine | None = None,
    ) -> None:
        """Initialize an empty ToolRegistry.

        This method initializes an empty ToolRegistry with a name and internal
        structures for storing tools and sub-registries.

        Args:
            engine: Optional shared execution engine. Its creator owns shutdown.
            name: Name of the tool registry. Defaults to a random
                "reg_<4-char>" string. For instance, "reg_1a3c".
            default_max_result_size: Default maximum result size in characters
                for all tools. Individual tools can override this via
                ``ToolMetadata.max_result_size``. Defaults to
                :data:`~toolregistry.llm.truncation.DEFAULT_MAX_RESULT_SIZE`
                (64,000 characters, about 16k tokens); pass ``None`` to
                disable the default cap, or ``0`` to truncate every result to
                the notice alone.
            default_max_result_tokens: Default maximum result size in tokens
                for all tools, converted to characters with
                :data:`toolregistry.llm.truncation.CHARS_PER_TOKEN` (a fixed
                estimate of 4). Individual tools can override this via
                ``ToolMetadata.max_result_tokens``. When both limits are
                set, the smaller effective one wins. None means no limit.
            persist_large_results: Store each truncated full result in a
                private per-run directory and register a ``read_result``
                tool that pages through it by opaque id.  The truncation
                header then names an id (``res_<32 hex>``), never a
                filesystem path.  Defaults to ``False``: nothing is written
                to disk.  Files are created with mode ``0600``, expire after
                24 hours, and are evicted oldest-first beyond a 64 MiB
                quota.
            result_store: A prepared store to use instead of building one
                from the retention arguments.  Supplying a store enables
                persistence even when *persist_large_results* is ``False``.
                The per-store retention of the injected store wins; the
                ``result_*`` keyword arguments below are ignored.
            result_ttl_seconds: Hard lifetime of a persisted result, in
                seconds, measured from creation.  Reads never extend it.
            result_idle_ttl_seconds: Sliding lifetime measured from the last
                successful read.  ``None`` disables the sliding deadline.
            result_quota_bytes: Total bytes the result directory may hold.
                Older results are evicted first, but the result being
                written is retained even when it alone is over quota.
            result_scope_policy: ``"optional"`` (default) accepts unscoped
                library writes; ``"required"`` requires a
                :class:`~toolregistry.llm.truncation.ResultScope`; and
                ``"session_required"`` additionally requires a session id.
                A missing scope under a required policy raises instead of
                silently writing a readable result.
            result_scope_provider: Callable that returns the
                :class:`~toolregistry.llm.truncation.ResultScope` to attach
                to results written by this registry.  When ``None`` the
                scope bound with
                :func:`~toolregistry.llm.truncation.use_result_scope` is
                used.  Server adapters pass an explicit provider instead of
                relying on context variables, because executor backends do
                not carry them across threads or processes.
            think_augment: Enable thought-augmented tool calling globally.
                When ``True``, a ``toolcall_reason`` property is
                included in every tool's schema so LLMs can articulate
                their rationale when calling tools.  Individual tools
                can override this via ``ToolMetadata.think_augment``.
                Defaults to ``False``.
            tool_discovery: Enable tool discovery on initialization.
                When ``True``, :meth:`enable_tool_discovery` is called
                automatically, registering a ``discover_tools`` tool
                that LLMs can use to discover other tools by exact
                name or natural language query.
                Defaults to ``False``.
            name_sep: Separator character used when combining namespace and
                method name into a tool name (e.g. ``"calculator-evaluate"``
                with ``"-"`` or ``"calculator.evaluate"`` with ``"."``).
                OpenAI requires ``"-"``; some providers allow ``"."``.
                Defaults to ``"-"``.
            derive_output_schemas: Derive each registered tool's output schema
                from its return annotation and store it in
                ``ToolMetadata.extra["output_schema"]``.  An explicit
                declaration on the tool always wins, and an annotation that
                cannot be resolved to a complete schema adds nothing.
                Only callables registered by the registry are derived; a
                pre-built ``Tool`` is registered or overridden as-is.
                Defaults to ``False``: publishing an ``outputSchema`` changes
                what MCP clients see, so enabling it is a deployment choice.

        Notes:
            This class uses private attributes `_tools` and `_sub_registries` internally
            to manage registered tools and sub-registries. These are not intended for
            external use.
        """
        super().__init__()
        if name is None:
            name = f"reg_{''.join(random.sample(string.hexdigits.lower(), 4))}"
        if default_max_result_size is not None and (
            isinstance(default_max_result_size, bool)
            or not isinstance(default_max_result_size, int)
            or default_max_result_size < 0
        ):
            raise ValueError(
                f"Invalid default_max_result_size {default_max_result_size!r}, "
                "must be a non-negative integer or None"
            )
        if default_max_result_tokens is not None and (
            isinstance(default_max_result_tokens, bool)
            or not isinstance(default_max_result_tokens, int)
            or default_max_result_tokens < 0
        ):
            raise ValueError(
                f"Invalid default_max_result_tokens {default_max_result_tokens!r}, "
                "must be a non-negative integer or None"
            )
        if result_store is not None and not isinstance(result_store, ResultStore):
            raise TypeError("result_store must be a ResultStore or None")
        if result_scope_policy not in (
            "optional",
            "required",
            "session_required",
        ):
            raise ValueError(
                f"Invalid result_scope_policy {result_scope_policy!r}, must be "
                "'optional', 'required', or 'session_required'"
            )
        if result_scope_provider is not None and not callable(result_scope_provider):
            raise TypeError("result_scope_provider must be callable or None")
        self.name = name
        self._resident_bindings: dict[int, tuple[Any, str, str]] = {}
        self._owns_engine = engine is None
        self._engine = engine if engine is not None else ExecutionEngine()
        self._thread_backend = self._engine.thread_backend
        self._process_backend = self._engine.process_backend
        self._inline_backend = self._engine.inline_backend
        self._execution_mode: Literal["process", "thread"] = "process"
        self._default_max_result_size = default_max_result_size
        self._default_max_result_tokens = default_max_result_tokens
        self._persist_large_results = persist_large_results or (
            result_store is not None
        )
        if result_store is not None:
            self._result_store = result_store
        elif self._persist_large_results:
            self._result_store = ResultStore(
                ttl=result_ttl_seconds,
                idle_ttl=result_idle_ttl_seconds,
                quota=result_quota_bytes,
                scope_policy=result_scope_policy,
            )
        else:
            self._result_store = None
        self._result_scope_provider = result_scope_provider
        self._builtin_read_result_tool = None
        self._think_augment = think_augment
        self._derive_output_schemas = derive_output_schemas
        self._name_sep: Literal["-", "."] = name_sep
        self._tool_discovery: ToolDiscoveryTool | None = None
        self._tool_discovery_mode: Literal["auto", "on", "off"] = "auto"
        self._tool_discovery_sync_lock = threading.Lock()
        # Depth of the mutation currently in progress, and whether an auto
        # reconciliation was requested while it was running.  Discovery
        # start/stop writes ``_tools``; doing that from a change callback
        # could resize a map an enclosing frame is iterating, so the callback
        # only marks it pending and the outermost mutation applies it.
        #
        # Neither field is thread-safe: ``+=`` is not atomic for an int
        # attribute, and the registry does not support concurrent mutation.
        # The copy-on-write swap in discovery start/stop is the backstop that
        # keeps an in-flight iterator safe.
        self._mutation_depth = 0
        self._discovery_sync_pending = False
        self._ptc = PtcController(self)

        # In auto mode discovery follows the deferred set, so it has to hear
        # about every change that can move a tool in or out of it.
        self.on_change(self._sync_tool_discovery)

        if self._persist_large_results:
            self._register_read_result_tool()

        if tool_discovery:
            self.enable_tool_discovery()

    def _register_read_result_tool(self) -> None:
        """Register the built-in ``read_result`` tool.

        The tool is only registered when result persistence is on: with
        no store there is nothing to read, and a tool that always fails
        would only pollute the model's tool list.
        """
        from .tools.tool import Tool, ToolMetadata

        self.register(
            Tool.from_function(
                self.read_result,
                name="read_result",
                description=(
                    "Read part of a tool result that was truncated for "
                    "context. Pass the id from a truncation header "
                    "('full output: res_...') and page through the full "
                    "output with offset and limit."
                ),
                metadata=ToolMetadata(
                    defer=False,
                    read_only_hint=True,
                    destructive_hint=False,
                    idempotent_hint=True,
                    open_world_hint=False,
                    # The bound method closes over the registry, which owns
                    # locks and a process pool and therefore cannot be
                    # pickled.  A thread keeps the read off the event loop
                    # without the failed pickle attempt a pool submit would
                    # make.  Dispatch also forces this tool onto the thread
                    # backend and binds the caller's scope there.
                    natural_backend="thread",
                ),
            )
        )
        self._builtin_read_result_tool = self.get_tool("read_result")

    def read_result(
        self,
        id: str,
        offset: int = 0,
        limit: int = DEFAULT_READ_RESULT_LIMIT,
    ) -> str:
        """Read a slice of a stored, truncated tool result.

        Access is checked against the scope this registry resolves for the
        current caller.  In library mode that scope is ``None`` and any
        valid id is readable, which preserves the old behavior.  Server
        adapters bind either a scope provider on the registry or a
        per-request ``read_result`` handler, so one agent cannot read
        another agent's result.

        When invoked through the tool machinery, the registry resolves the
        caller's scope on the dispatching thread and runs the read on the
        thread backend, even if a process backend was requested: the result
        directory is process-local and the registry cannot be pickled.

        Args:
            id: Opaque result id from a truncation header (``res_<32 hex>``).
            offset: Character offset to start at.
            limit: Maximum number of characters to return.

        Returns:
            The requested slice of the full result.

        Raises:
            ValueError: If the id is not a valid result id, is unknown, is
                not owned by the caller's scope, has expired, is corrupt,
                or *offset*/*limit* is not a non-negative integer.
            RuntimeError: If result persistence is not enabled.
        """
        if self._result_store is None:
            raise RuntimeError("result persistence is not enabled")
        return self._result_store.read(
            id,
            offset=offset,
            limit=limit,
            scope=self._current_result_scope(),
        )

    def _current_result_scope(self) -> ResultScope | None:
        """Return the owner scope for results written and read here.

        An explicit provider wins over the context variable.  Server
        adapters use a provider so the scope is bound per request and does
        not depend on executor backends carrying a context variable into a
        worker thread or process.
        """
        if self._result_scope_provider is not None:
            return self._result_scope_provider()
        return current_result_scope()

    def _builtin_read_result_submission(
        self, tool_obj: "Tool"
    ) -> tuple[Any, Callable[..., Any]]:
        """Return a thread backend and a scope-bound thunk for ``read_result``.

        The tool body runs in a worker thread, which does not inherit the
        caller's context variable.  Resolve the scope here, on the
        dispatching thread, and bind it inside the worker so the library
        convenience API (``use_result_scope``) and the explicit provider
        agree.  The built-in reader is local file I/O and its callable
        closes over the registry, so it always uses the thread backend; a
        process submit would try to pickle the registry and its locks.

        Args:
            tool_obj: The registered built-in ``read_result`` tool.

        Returns:
            The thread backend and a zero-signature-keyword callable that
            runs the tool with the caller's scope bound.
        """
        scope = self._current_result_scope()

        def run_with_scope(**kwargs: Any) -> Any:
            token = result_scope_var.set(scope)
            try:
                return tool_obj.run(kwargs)
            finally:
                result_scope_var.reset(token)

        return self._thread_backend, run_with_scope

    @property
    def name_sep(self) -> Literal["-", "."]:
        """Separator used between a namespace and a tool name.

        Registration paths use this to derive the key a tool will be
        stored under, without reaching into the private attribute.
        """
        return self._name_sep

    @name_sep.setter
    def name_sep(self, value: Literal["-", "."]) -> None:
        """Set the namespace separator, re-keying registered tools.

        Every registered tool that carries a namespace is renamed with the new
        separator.  Override and disabled records are re-keyed alongside it, so
        the registry never mixes separators and a disabled tool stays disabled.
        Remote integration bookkeeping follows too, so a later ``refresh()``
        sees unchanged names instead of a remove/add cycle.  Unqualified tools
        are untouched.  The tool-discovery index is marked stale because every
        indexed document id changed.

        Args:
            value: ``"-"`` or ``"."``.

        Raises:
            ValueError: If *value* is anything else, or if re-keying would make
                two tools collide.  The collision guard is reachable only for
                hand-built ``Tool`` instances: registration normalizes names, so
                two registered keys cannot collapse across separators.
                Validation lives here so the admin API does not need its own
                copy of the check.
        """
        if value not in ("-", "."):
            raise ValueError("name_sep must be '-' or '.'")
        if value == self._name_sep:
            return

        rekeyed: dict[str, Tool] = {}
        remap: dict[str, str] = {}
        for name, tool in self._tools.items():
            new_tool = tool.requalify(tool.namespace, value) if tool.namespace else tool
            if new_tool.name in rekeyed:
                raise ValueError(
                    f"Cannot change name_sep: {name!r} would collide with an "
                    f"existing tool at {new_tool.name!r}."
                )
            rekeyed[new_tool.name] = new_tool
            remap[name] = new_tool.name

        self._tools = rekeyed
        self._sync_overrides(
            lambda name, displaced: (
                remap.get(name, name),
                displaced.requalify(displaced.namespace, value)
                if displaced.namespace
                else displaced,
            )
        )
        self._rekey_disabled(remap)
        self._rekey_integration_names(remap)
        if self._tool_discovery is not None:
            self._tool_discovery._mark_dirty()
        self._name_sep = value

    def __contains__(self, name: str) -> bool:
        """Check if a tool with the given name is registered.

        Args:
            name (str): Name of the tool to check.

        Returns:
            bool: True if tool is registered, False otherwise.
        """
        return name in self._tools

    def __repr__(self):
        """Return the JSON representation of the registry for debugging purposes.

        Returns:
            str: JSON string representation of the registry.
        """
        return json.dumps(self.get_schemas(), indent=2)

    def __str__(self):
        """Return the JSON representation of the registry as a string.

        Returns:
            str: JSON string representation of the registry.
        """
        return json.dumps(self.get_schemas(), indent=2)

    def __getitem__(self, key: str) -> Callable[..., Any] | None:
        """Enable key-value access to retrieve callables.

        Args:
            key (str): Name of the function.

        Returns:
            Optional[Callable[..., Any]]: The function to call, or None if not found.
        """
        return self.get_callable(key)

    # ============== Lifecycle ==============
    async def close_async(self, wait: bool = False) -> None:
        """Close all persistent connections and execution resources (async).

        Closes MCP and OpenAPI integrations that hold persistent
        connections or HTTP clients, then shuts down the thread and process
        execution backends.  With ``wait=False`` (the default) shutdown is
        non-blocking and work already running or queued is abandoned; with
        ``wait=True`` it drains that work before returning.  The backends
        recreate their pools lazily, so the registry remains usable; calling
        this repeatedly is safe.

        Args:
            wait: Drain in-flight and queued execution before returning.
        """
        for integration in self._mcp_integrations:
            await integration.close()
        for integration in self._openapi_integrations:
            await integration.close_async()
        self._mcp_integrations.clear()
        self._openapi_integrations.clear()
        self._shutdown_execution_backends(wait=wait)

    def close(self, wait: bool = False) -> None:
        """Close all persistent connections and execution resources (sync).

        Closes MCP and OpenAPI integrations, then shuts down the thread and
        process execution backends.  With ``wait=False`` (the default)
        shutdown is non-blocking and work already running or queued is
        abandoned; with ``wait=True`` it drains that work before returning.
        The backends recreate their pools lazily, so the registry remains
        usable; calling this repeatedly is safe.

        Args:
            wait: Drain in-flight and queued execution before returning.
        """
        for integration in self._mcp_integrations:
            integration.close_sync()
        self._mcp_integrations.clear()
        for integration in self._openapi_integrations:
            integration.close()
        self._openapi_integrations.clear()
        self._shutdown_execution_backends(wait=wait)

    def _shutdown_execution_backends(self, wait: bool = False) -> None:
        """Shut down the thread and process pools.

        ``wait=False`` keeps ``close()`` fast and discards in-flight work;
        ``wait=True`` drains it.  The backend objects stay in place: both
        clear their pool on shutdown and create a new one on the next submit,
        so the registry remains usable without losing any custom
        configuration on the backend.
        """
        if self._owns_engine:
            self._engine.shutdown(wait=wait)

    async def __aenter__(self) -> "ToolRegistry":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close_async()

    def __enter__(self) -> "ToolRegistry":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ============== Think-augment toggle ==============
    def enable_think_augment(self) -> None:
        """Enable thought-augmented tool calling globally.

        When enabled, a ``toolcall_reason`` property is included in
        every tool's schema (via :meth:`get_schemas`) so that LLMs can
        articulate their rationale when calling tools.  Individual tools
        can still override this via ``ToolMetadata.think_augment``.

        Reference: https://arxiv.org/abs/2601.18282
        """
        self._think_augment = True

    def disable_think_augment(self) -> None:
        """Disable thought-augmented tool calling globally.

        When disabled, the ``toolcall_reason`` property is stripped from
        tool schemas produced by :meth:`get_schemas`, unless a tool
        explicitly opts in via ``ToolMetadata.think_augment = True``.
        """
        self._think_augment = False

    # ============== PTC (Programmatic Tool Calling) ==============
    @property
    def ptc(self) -> PtcController:
        """PTC (Programmatic Tool Calling) controller.

        Use ``registry.ptc.enable()`` to register a ``code_execution``
        tool that lets LLMs write Python code with registered tools
        callable in the namespace.

        Example::

            registry.ptc.enable(timeout=30)
            registry.ptc.disable()
            registry.ptc.enabled           # bool
            registry.ptc.last_invocation_id  # str | None
        """
        return self._ptc

    # ============== Presentation ==============
    def list_tools(self, include_disabled: bool = False) -> list[str]:
        """List registered tools.

        Args:
            include_disabled: If ``True``, include disabled tools in the
                result.  Defaults to ``False`` (only enabled tools).

        Returns:
            List[str]: A list of tool names.
        """
        if include_disabled:
            return list(self._tools.keys())
        return [n for n in self._tools if self.is_enabled(n)]

    def get_available_tools(self) -> list[str]:
        """Deprecated: use :meth:`list_tools` instead."""
        warnings.warn(
            "get_available_tools() is deprecated, use list_tools() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.list_tools()

    def list_all_tools(self) -> list[str]:
        """Deprecated: use ``list_tools(include_disabled=True)`` instead."""
        warnings.warn(
            "list_all_tools() is deprecated, "
            "use list_tools(include_disabled=True) instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.list_tools(include_disabled=True)

    def get_tools_status(self) -> list[dict[str, Any]]:
        """Get status information for all registered tools.

        Returns a list of dictionaries containing status information for each
        tool, including enable/disable state, metadata summary, and tags.

        Returns:
            list[dict[str, Any]]: List of tool status dictionaries, each
                containing:

                - name (str): Tool name (with namespace prefix if applicable)
                - enabled (bool): Whether the tool is currently enabled
                - reason (str | None): Reason for disabling, if disabled
                - namespace (str | None): Namespace the tool belongs to
                - tags (list[str]): Sorted union of predefined and custom tags
                - locality (str): ``"local"``, ``"remote"``, or ``"any"``
                - is_async (bool): Whether the tool requires async execution
                - source (str): Origin of the tool (e.g. ``"native"``,
                  ``"mcp"``, ``"openapi"``, ``"langchain"``)
                - source_detail (str): Extra detail about the tool's origin
                  (e.g. transport URI, spec URL, class name)
                - think_augment (bool | None): Think-augmented calling setting
                - defer (bool): Whether the tool is deferred from initial prompt
                - title (str | None): Human-readable display title, if set
                - execution_hints (dict[str, bool]): Resolved boolean
                  execution hints (the ``*_hint`` fields), including values
                  derived from tags; unset hints are omitted.  ``title`` is
                  reported separately and is not part of this mapping.

        Example:
            >>> registry = ToolRegistry()
            >>> registry.register(my_tool)
            >>> registry.disable("my_tool", reason="Under maintenance")
            >>> registry.get_tools_status()
            [
                {
                    "name": "my_tool",
                    "enabled": False,
                    "reason": "Under maintenance",
                    "namespace": None,
                    "tags": [],
                    "locality": "any",
                    "is_async": False,
                    "think_augment": None,
                    "defer": False,
                    "title": None,
                    "execution_hints": {},
                }
            ]
        """
        status_list: list[dict[str, Any]] = []
        for tool_name, tool in self._tools.items():
            enabled = self.is_enabled(tool_name)
            reason = self.get_disable_reason(tool_name) if not enabled else None
            meta = tool.metadata
            status_list.append(
                {
                    "name": tool_name,
                    "enabled": enabled,
                    "reason": reason,
                    "namespace": tool.namespace,
                    "tags": sorted(meta.all_tags),
                    "locality": meta.locality,
                    "is_async": meta.is_async,
                    "source": meta.source,
                    "source_detail": meta.source_detail,
                    "think_augment": meta.think_augment,
                    "defer": meta.defer,
                    "title": meta.title,
                    "execution_hints": meta.execution_hints,
                }
            )
        return status_list

    def get_deferred_summaries(self) -> list[dict[str, str | None]]:
        """Get name and first-sentence description for deferred tools.

        Useful for injecting into system prompts so the LLM knows which
        additional tools are available via ``discover_tools``.

        Only enabled tools with ``ToolMetadata.defer=True`` are included.

        Returns:
            List of dicts with keys:

            - ``name`` (str): Tool name.
            - ``description`` (str): First sentence of the tool description.
            - ``namespace`` (str | None): Tool namespace, if any.
        """

        def _first_sentence(text: str) -> str:
            line = text.split("\n")[0].strip()
            dot = line.find(". ")
            return line[: dot + 1] if dot != -1 else line

        return [
            {
                "name": t.name,
                # Prefer search_hint as bullet description if set; it is
                # intentionally curated to be short.  Fall back to the
                # first sentence of the full description.
                "description": (
                    t.metadata.search_hint
                    if t.metadata and t.metadata.search_hint
                    else _first_sentence(t.description or "")
                ),
                "namespace": t.namespace,
            }
            for t in self._tools.values()
            if t.metadata and t.metadata.defer and self.is_enabled(t.name)
        ]

    def apply_metadata_config(self, overrides: "dict[str, Any]") -> None:
        """Apply ``tool_metadata`` overrides from a loaded ``ToolConfig``.

        Accepts ``dict[str, ToolMetadataOverride]`` (as returned by
        ``ToolConfig.tool_metadata``) or plain ``dict[str, dict]``.
        Silently skips tool names not present in the registry.

        Args:
            overrides: Mapping of exact tool name → metadata override.
                Each value must provide ``search_hint`` (str), ``defer``
                (``bool | None``), ``title`` (``str | None``), and the
                execution hints ``read_only_hint``, ``destructive_hint``,
                ``idempotent_hint`` and ``open_world_hint`` (each
                ``bool | None``) as attributes or dict keys.  ``None``
                leaves the registered value untouched; an explicit
                ``False`` is applied.

        Note:
            ``None`` here means "skip this field" — the already-registered
            value is kept.  That differs from the config loader, where
            ``None`` means "no override was declared", and from
            :meth:`update_tool_metadata`, where ``title=None`` clears the
            field.  An explicit ``False`` is always applied, never treated
            as "unset".
        """
        override_fields = (
            "title",
            "read_only_hint",
            "destructive_hint",
            "idempotent_hint",
            "open_world_hint",
        )
        for name, override in overrides.items():
            tool = self._tools.get(name)
            if tool is None:
                continue
            if isinstance(override, dict):
                hint = override.get("search_hint", "")
                defer = override.get("defer")
                field_values = {f: override.get(f) for f in override_fields}
            else:
                hint = getattr(override, "search_hint", "")
                defer = getattr(override, "defer", None)
                field_values = {f: getattr(override, f, None) for f in override_fields}
            meta_updates: dict[str, object] = {}
            if hint:
                meta_updates["search_hint"] = hint
            if defer is not None:
                meta_updates["defer"] = defer
            for field_name, value in field_values.items():
                if value is not None:
                    meta_updates[field_name] = value
            if meta_updates:
                self._replace_tool_metadata(tool.name, **meta_updates)

    def get_schemas(
        self,
        tool_name: str | None = None,
        *,
        api_format: API_FORMATS = "openai-chat",
        tags: set[str | ToolTag] | None = None,
        exclude_tags: set[str | ToolTag] | None = None,
        sort: bool = True,
        include_deferred: bool = True,
    ) -> list[dict[str, Any]]:
        """Get tool definitions as JSON Schema dicts for a target API format.

        When no specific tool_name is given, only enabled tools are returned.
        Tools can be filtered by tags and sorted for deterministic ordering.

        Args:
            tool_name: Optional name of specific tool to get schema for.
                When set, tag filtering and sorting are skipped.
            api_format: Target API format. Defaults to ``"openai-chat"``.
            tags: If set, only include tools matching ANY of these tags.
            exclude_tags: Exclude tools matching ANY of these tags.
            sort: If True (default), sort tools by name for deterministic
                ordering. Stable sorting improves prompt cache hit rates.
            include_deferred: If False, exclude tools with
                ``metadata.defer == True``. Defaults to True for backward
                compatibility. Set to False when tool search is enabled so
                that deferred tools are only discovered via search.

        Returns:
            A list of tool definition dicts in the specified API format.
        """
        from .llm.tool_calls import _normalize_api_format

        api_format = _normalize_api_format(api_format)

        if tool_name:
            target_tool = self.get_tool(tool_name)
            tools = [target_tool] if target_tool else []
        else:
            # Only return enabled tools
            tools = [t for t in self._tools.values() if self.is_enabled(t.name)]

            # Defer filter
            if not include_deferred:
                tools = [t for t in tools if not t.metadata.defer]

            # Tag inclusion filter
            if tags is not None:
                include = {t.value if isinstance(t, ToolTag) else t for t in tags}
                tools = [t for t in tools if t.metadata.all_tags & include]

            # Tag exclusion filter
            if exclude_tags is not None:
                exclude = {
                    t.value if isinstance(t, ToolTag) else t for t in exclude_tags
                }
                tools = [t for t in tools if not (t.metadata.all_tags & exclude)]

            # Stable sort by name
            if sort:
                tools.sort(key=lambda t: t.name)

        schemas = []
        for tool in tools:
            # Resolve effective think_augment: per-tool overrides registry
            effective = tool.metadata.think_augment
            if effective is None:
                effective = self._think_augment
            schemas.append(tool.get_schema(api_format, _think_augment=effective))
        return schemas

    def get_tools_json(
        self,
        tool_name: str | None = None,
        *,
        api_format: API_FORMATS = "openai-chat",
        tags: set[str | ToolTag] | None = None,
        exclude_tags: set[str | ToolTag] | None = None,
        sort: bool = True,
        include_deferred: bool = True,
    ) -> list[dict[str, Any]]:
        """Deprecated: use :meth:`get_schemas` instead."""
        warnings.warn(
            "get_tools_json() is deprecated, use get_schemas() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.get_schemas(
            tool_name,
            api_format=api_format,
            tags=tags,
            exclude_tags=exclude_tags,
            sort=sort,
            include_deferred=include_deferred,
        )
