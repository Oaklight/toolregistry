import copy
import dataclasses
import inspect
import warnings
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, TypeVar, get_type_hints

from ..executor._helpers import should_inject_context
from ..executor._types import ExecutionContext
from .names import NameSeparator, qualify_name
from .validation import (
    HINT_METADATA_FIELDS as HINT_METADATA_FIELDS,
    validate_metadata_field as validate_metadata_field,
)
from .parameter_models import (
    _generate_parameters_model,
    _normalize_union_keywords,
    _simplify_nullable_schemas,
    warn_untyped_parameters,
)
from ..llm.tool_calls import API_FORMATS
from .metadata import (
    DECLARABLE_TOOL_METADATA_FIELDS as DECLARABLE_TOOL_METADATA_FIELDS,
    ToolMetadata,
    ToolTag as ToolTag,
    _F as _F,
    _IMMUTABLE_METADATA_TYPES as _IMMUTABLE_METADATA_TYPES,
    _PIPELINE_METADATA_FIELDS as _PIPELINE_METADATA_FIELDS,
    _TOOL_METADATA_ATTR as _TOOL_METADATA_ATTR,
    _TOOL_METADATA_DEFAULTS as _TOOL_METADATA_DEFAULTS,
    _copy_extra as _copy_extra,
    _declared_tool_metadata,
    _field_default as _field_default,
    _merge_declared_metadata,
    copy_tool_metadata as copy_tool_metadata,
    tool_metadata as tool_metadata,
)
from .schema import (
    TOOLCALL_REASON_PROPERTY,
    _NULL_BRANCH as _NULL_BRANCH,
    _NESTED_SCHEMA_CHILD_KEYS as _NESTED_SCHEMA_CHILD_KEYS,
    _NESTED_SCHEMA_MAP_KEYS as _NESTED_SCHEMA_MAP_KEYS,
    _add_null_branch as _add_null_branch,
    _allows_null as _allows_null,
    _apply_flattened_parameters,
    _gemini_nullable_types,
    _gemini_rewrite_type_list as _gemini_rewrite_type_list,
    _restore_child_null as _restore_child_null,
    _restore_dropped_nulls,
    _restore_property_nulls as _restore_property_nulls,
)
from .wrapper import BaseToolWrapper, _FunctionToolWrapper
from ..utils import compute_schema_hash, normalize_tool_name


_ToolT = TypeVar("_ToolT", bound="Tool")


@dataclass(frozen=True, init=False)
class Tool:
    """Base class representing an executable tool/function.

    Provides core functionality for:
        - Function wrapping and metadata management
        - Parameter validation
        - Synchronous/asynchronous execution
        - JSON schema generation

    Note:
        Frozen semantics are shallow — field reassignment is prevented
        but mutable containers (``parameters`` dict, ``metadata.tags``
        set) can still be modified in place.  Mutation should only occur
        during ``__init__``.
    """

    name: str
    """The name of the tool.

    Used as the primary identifier when calling the tool.
    Must be unique within a tool registry.
    """

    description: str
    """Detailed description of the tool's functionality.

    Should clearly explain what the tool does, its purpose,
    and any important usage considerations.
    """

    parameters: dict[str, Any]
    """Parameter schema defining the tool's expected inputs.

    Follows JSON Schema format. Automatically generated from
    the wrapped function's type hints when using from_function().
    """

    callable: Callable[..., Any]
    """The tool's callable, always a :class:`BaseToolWrapper` at runtime.

    Use ``call_sync()`` / ``call_async()`` for sync/async transparent
    execution.
    """

    metadata: ToolMetadata
    """Behavioral and classification metadata for this tool.

    Contains execution hints (``is_async``, ``is_concurrency_safe``,
    ``timeout``) and classification tags (``tags``, ``custom_tags``).
    """

    parameters_model: Any | None
    """Type used for parameter validation.

    Automatically generated from the wrapped function's type hints
    when using from_function(). Can be None for tools without
    parameter validation.
    """

    namespace: str | None
    """The namespace this tool belongs to.

    Used to group tools logically and avoid name collisions.
    When set, the tool's ``name`` is typically prefixed as
    ``{namespace}-{method_name}``.  This field stores the
    *original* namespace string (after normalization) so that
    downstream code can reliably determine group membership
    without parsing the ``name`` field.
    """

    method_name: str | None
    """The original method/function name before namespace prefixing.

    Preserved so that the base name can be recovered without
    ambiguity even when the ``name`` field contains a namespace
    prefix joined by ``-`` (which ``normalize_tool_name`` would
    otherwise convert to ``_``).
    """

    def __init__(
        self,
        *,
        name: str,
        description: str,
        parameters: dict[str, Any],
        callable: Callable[..., Any],
        metadata: ToolMetadata | None = None,
        parameters_model: Any | None = None,
        namespace: str | None = None,
        method_name: str | None = None,
        is_async: bool | None = None,
    ) -> None:
        # NOTE: dataclasses.replace() re-runs __init__ on every copy.
        # _normalize_parameters and schema_hash computation are
        # idempotent, so this is safe but does redundant work.
        if metadata is None:
            metadata = (
                ToolMetadata(is_async=is_async)
                if is_async is not None
                else ToolMetadata()
            )
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "description", description)
        object.__setattr__(self, "parameters", self._normalize_parameters(parameters))
        object.__setattr__(self, "callable", callable)
        object.__setattr__(self, "parameters_model", parameters_model)
        object.__setattr__(self, "namespace", namespace)
        object.__setattr__(self, "method_name", method_name)
        computed_hash = compute_schema_hash(self.parameters)
        if not metadata.schema_hash:
            metadata = dataclasses.replace(metadata, schema_hash=computed_hash)
        elif metadata.schema_hash != computed_hash:
            warnings.warn(
                f"schema_hash for tool '{name}' does not describe its "
                "parameters after normalization. The supplied value is kept "
                "verbatim, so metadata.schema_hash keeps reporting it rather "
                "than the hash of these parameters; pass a matching value or "
                "use Tool.with_parameters() when replacing a schema.",
                UserWarning,
                stacklevel=2,
            )
        object.__setattr__(self, "metadata", metadata)

    def __getstate__(self) -> dict[str, Any]:
        """Avoid pickling the dynamically created TypedDict on Python 3.11+."""
        state = self.__dict__.copy()
        model = self.parameters_model
        if (
            isinstance(self.callable, _FunctionToolWrapper)
            and isinstance(model, type)
            and model.__module__ == "toolregistry._vendor.validate"
        ):
            state["parameters_model"] = None
            state["_rebuild_parameters_model"] = True
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        """Restore native parameter validation after deserialization.

        Regeneration can fail for annotations that no longer resolve in the
        loading process (local classes, optional dependencies).  The tool is
        then restored without parameter validation and a ``UserWarning``
        says so, matching ``Tool.from_function``.  With warnings escalated
        to errors (``python -W error``) that warning raises and the tool
        still fails to load.
        """
        rebuild = state.pop("_rebuild_parameters_model", False)
        for key, value in state.items():
            object.__setattr__(self, key, value)
        if rebuild and isinstance(self.callable, _FunctionToolWrapper):
            try:
                model = _generate_parameters_model(self.callable.fn)
            except Exception as e:  # pragma: no cover - exotic annotations
                warnings.warn(
                    f"Failed to regenerate parameter model for "
                    f"'{self.name}' after unpickling: {e}. "
                    "The tool will be usable without parameter validation.",
                    UserWarning,
                    stacklevel=2,
                )
                model = None
            object.__setattr__(self, "parameters_model", model)

    @classmethod
    def _normalize_parameters(cls, parameters: dict[str, Any]) -> dict[str, Any]:
        """Normalize and flatten a parameter schema at construction time.

        Ensures the schema is {type: object, properties: {...}},
        then runs flatten_schema to resolve $ref, merge
        allOf, simplify anyOf/oneOf, and strip unsupported
        keywords.  The result is a clean, wire-safe JSON Schema that
        faithfully represents the function signature.
        """
        from .._vendor.jsonschema import flatten_schema

        if parameters.get("type") != "object":
            parameters = {"type": "object", "properties": {}}
        elif not isinstance(parameters.get("properties"), dict):
            parameters = {**parameters, "properties": {}}

        original = copy.deepcopy(parameters)
        flattened = flatten_schema(parameters, strip_keys=cls._EXTRA_STRIP_KEYS)
        _restore_dropped_nulls(flattened, original)
        return flattened

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dict, excluding non-serializable fields."""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
            "metadata": dataclasses.asdict(self.metadata),
            "namespace": self.namespace,
            "method_name": self.method_name,
        }

    def model_dump(self) -> dict[str, Any]:
        """Backward-compatible alias for :meth:`to_dict`."""
        return self.to_dict()

    @property
    def is_async(self) -> bool:
        """Whether the tool requires async execution.

        Backward-compatible proxy to ``metadata.is_async``.
        """
        return self.metadata.is_async

    @property
    def execution_hints(self) -> dict[str, bool]:
        """Resolved execution hints from :attr:`metadata`.

        Convenience proxy to ``metadata.execution_hints``; see
        :attr:`ToolMetadata.execution_hints` for the tri-state contract
        and tag-derivation rule.  ``title`` is not part of this mapping;
        read :attr:`ToolMetadata.title` for the display name.
        """
        return self.metadata.execution_hints

    @property
    def declared_execution_hints(self) -> dict[str, bool]:
        """Explicitly declared execution hints, excluding tag-derived values.

        Convenience proxy to :attr:`ToolMetadata.declared_execution_hints`;
        transports should publish this mapping rather than the resolved one.
        """
        return self.metadata.declared_execution_hints

    @property
    def fn(self) -> Callable[..., Any]:
        """Return the underlying unwrapped function.

        For native tools (registered via ``from_function``), returns the
        original Python function.  For integration tools (MCP, OpenAPI,
        LangChain), returns the wrapper itself.
        """
        if isinstance(self.callable, _FunctionToolWrapper):
            return self.callable.fn
        return self.callable

    @property
    def qualified_name(self) -> str:
        """Return the fully-qualified tool name.

        ``name`` is authoritative: registration and every namespace operation
        rebuild it from ``namespace``, ``method_name`` and the registry
        separator (see :meth:`requalify`).  The property therefore simply
        exposes ``name``.

        Returns:
            str: The qualified name of the tool.
        """
        return self.name

    @classmethod
    def from_function(
        cls,
        func: Callable[..., Any],
        name: str | None = None,
        description: str | None = None,
        namespace: str | None = None,
        method_name: str | None = None,
        metadata: ToolMetadata | None = None,
        sep: NameSeparator = "-",
        *,
        localns: Mapping[str, Any] | None = None,
        derive_output_schema: bool = False,
    ) -> "Tool":
        """Factory method to create Tool from callable.

        Automatically:
            - Extracts function metadata
            - Generates parameter schema
            - Optionally derives the output schema from the return annotation
            - Handles async/sync detection

        Args:
            func: Function to convert to tool.
            name: Override tool name (defaults to function name).
            description: Override description (defaults to docstring).
            namespace: Namespace the tool belongs to.
            method_name: Original method name of the tool.
            metadata: Optional ToolMetadata; ``is_async`` is always
                auto-detected and will override the value in *metadata*.
            sep: Separator between *namespace* and the tool name.  Pass the
                registry's ``name_sep`` so the resulting name matches the
                registry key.
            localns: Names visible only to the function that defined the
                annotations, typically ``locals()`` from that function.  An
                annotation that names a function-local type or
                ``Annotated``/``Field`` pair cannot be resolved through the
                function's globals; passing the namespace lets it resolve.
                ``None`` (default) resolves through the globals alone, and
                an annotation that still cannot resolve keeps the existing
                fallback warning and ``metadata.unresolved_parameters``
                entry.
            derive_output_schema: Derive a JSON Schema from the return
                annotation and store it in
                ``metadata.extra["output_schema"]`` when the tool does not
                already declare one.  An annotation that cannot be resolved
                to a complete schema adds nothing, so it never publishes an
                empty contract.  Defaults to ``False``; the registry switch
                ``derive_output_schemas`` forwards its value here.

        Returns:
            Tool: Configured Tool instance.

        Raises:
            ValueError: For unnamed lambda functions.
        """
        func_name = name or getattr(func, "__name__", "<unknown>")

        if func_name == "<lambda>":
            raise ValueError("You must provide a name for lambda functions")

        func_name = normalize_tool_name(func_name)

        # Determine the method_name: use provided value, or fall back to
        # the normalized function name (before namespace prefixing).
        resolved_method_name = method_name or func_name

        func_doc = description or func.__doc__ or ""
        is_async = inspect.iscoroutinefunction(func)

        # Build metadata: start from caller-supplied or default, then
        # force is_async to the auto-detected value.
        declared = _declared_tool_metadata(func)
        if metadata is None:
            metadata = ToolMetadata(is_async=is_async, **declared)
        else:
            metadata = dataclasses.replace(
                _merge_declared_metadata(metadata, declared),
                is_async=is_async,
            )

        parameters_model = None
        try:
            parameters_model = _generate_parameters_model(func, localns=localns)
        except Exception as e:
            warnings.warn(
                f"Failed to generate parameter model for '{func_name}': {e}. "
                "The tool will be registered without parameter validation.",
                UserWarning,
                stacklevel=2,
            )
            parameters_model = None
        if parameters_model is not None:
            from .._vendor.validate import json_schema as _json_schema

            schema = _json_schema(parameters_model)
            if getattr(parameters_model, "_has_var_keyword", False):
                schema["additionalProperties"] = True
            schema = _normalize_union_keywords(schema)
            parameters_schema = _simplify_nullable_schemas(schema)
        else:
            parameters_schema = {}
        degraded = tuple(
            sorted(getattr(parameters_model, "_degraded_parameter_names", ()))
        )
        if degraded:
            # Record the fallback on the metadata so a server can report the
            # unconstrained parameters instead of publishing the empty
            # schema as if it were the contract (#466).
            metadata = dataclasses.replace(metadata, unresolved_parameters=degraded)
        if derive_output_schema and "output_schema" not in metadata.extra:
            # An explicit declaration always wins: presence of the key is
            # enough, even when its value is falsy.  A derivation that cannot
            # resolve the whole return shape adds nothing.
            from .output_schema import derive_output_schema as _derive_output_schema

            derived = _derive_output_schema(func, localns=localns)
            if derived is not None:
                metadata = dataclasses.replace(
                    metadata,
                    extra={**metadata.extra, "output_schema": derived},
                )
        # Wrap bare functions so Tool.callable is always a BaseToolWrapper.
        if not isinstance(func, BaseToolWrapper):
            param_names = [n for n in inspect.signature(func).parameters if n != "_ctx"]
            wrapper = _FunctionToolWrapper(fn=func, name=func_name, params=param_names)
        else:
            wrapper = func

        tool = cls(
            name=func_name,
            description=func_doc,
            parameters=parameters_schema,
            callable=wrapper,
            metadata=metadata,
            parameters_model=parameters_model if parameters_model is not None else None,
            method_name=resolved_method_name,
        )
        warn_untyped_parameters(
            func_name,
            tool.parameters,
            getattr(parameters_model, "_parameter_annotations", {}),
            getattr(parameters_model, "_degraded_parameter_names", set()),
        )

        if namespace:
            tool = tool.update_namespace(namespace, sep=sep)

        return tool

    #: Schema keys stripped during parameter normalization.
    #: title and nullable are Pydantic v2 artifacts that most LLM
    #: providers either reject or misinterpret.
    _EXTRA_STRIP_KEYS: ClassVar[set[str]] = {"title", "nullable"}

    def get_schema(
        self,
        api_format: API_FORMATS = "openai-chat",
        *,
        _think_augment: bool | None = None,
    ) -> dict[str, Any]:
        """Generate schema representation of tool for a target API format.

        Parameters are already flattened and sanitized at construction
        (see :meth:`_normalize_parameters`).  This method wraps them in
        the target provider format and optionally injects a
        ``toolcall_reason`` property for think-augmented calling.

        Args:
            api_format: Target API format. One of ``"openai-chat"``,
                ``"openai-responses"``, ``"anthropic"``, ``"gemini"``.
            _think_augment: Override for toolcall_reason injection.
                ``True`` → include, ``False``/``None`` → exclude.
                When ``None``, falls back to
                ``self.metadata.think_augment``.  Used by
                :meth:`ToolRegistry.get_schemas` to pass the resolved
                effective value.

        Returns:
            Provider-specific tool definition dict.
        """
        from ..llm._rosetta import _make_ir_tool_definition
        from ..llm.tool_calls import _get_tool_ops, _normalize_api_format

        api_format = _normalize_api_format(api_format)

        # Resolve effective think_augment: explicit override > per-tool metadata
        effective = (
            _think_augment
            if _think_augment is not None
            else self.metadata.think_augment
        )
        should_include_reason = effective is True

        base_props = self.parameters.get("properties", {})
        if should_include_reason:
            params = {
                **self.parameters,
                "properties": {
                    **base_props,
                    "toolcall_reason": TOOLCALL_REASON_PROPERTY,
                },
            }
        else:
            params = {**self.parameters, "properties": dict(base_props)}

        ir_tool = _make_ir_tool_definition(self.name, self.description, params)

        if api_format == "rosetta-ir":
            return ir_tool

        ops = _get_tool_ops(api_format)
        result = ops.ir_tool_definition_to_p(ir_tool)

        if api_format == "gemini":
            # Unwrap the function_declarations wrapper to return a single
            # tool definition, consistent with other format outputs.
            declaration = result["function_declarations"][0]
            _gemini_nullable_types(declaration.get("parameters"))
            return declaration

        _apply_flattened_parameters(result, params, api_format)
        return result

    def get_json_schema(
        self,
        api_format: API_FORMATS = "openai-chat",
    ) -> dict[str, Any]:
        """Deprecated: use :meth:`get_schema` instead."""
        import warnings

        warnings.warn(
            "get_json_schema() is deprecated, use get_schema() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.get_schema(api_format)

    def describe(
        self,
        api_format: API_FORMATS = "openai-chat",
    ) -> dict[str, Any]:
        """Deprecated: use :meth:`get_schema` instead."""
        import warnings

        warnings.warn(
            "describe() is deprecated, use get_schema() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.get_schema(api_format)

    def validate_parameters(self, parameters: dict[str, Any]) -> dict[str, Any]:
        """Validate parameters against tool schema.

        Args:
            parameters: Raw input parameters.

        Returns:
            Validated and normalized parameters.
        """
        if self.parameters_model is None:
            return parameters

        from .._vendor.validate import validate as _validate_fn

        validated = _validate_fn(parameters, self.parameters_model, coerce=True)

        if getattr(self.parameters_model, "_has_var_keyword", False):
            return validated

        declared = set(
            get_type_hints(self.parameters_model, include_extras=True).keys()
        )
        return {k: validated[k] for k in declared if k in validated}

    _validate_parameters = validate_parameters  # backward compat

    def run(
        self,
        parameters: dict[str, Any],
        *,
        ctx: ExecutionContext | None = None,
    ) -> Any:
        """Execute tool synchronously.

        Delegates to ``callable.call_sync()`` which handles sync/async
        callable transparency.  Exceptions propagate directly.

        Args:
            parameters: Input parameters for the tool.
            ctx: Optional execution context.  Passed to the tool as
                ``_ctx`` when the tool declares that parameter (a fresh
                context is created when omitted); otherwise ignored.

        Returns:
            The tool execution result.

        Raises:
            Exception: Any exception raised during validation or execution.

        Note:
            Result size truncation (via ``max_result_size``) is only applied
            when tools are executed through
            ``ToolRegistry.execute_tool_calls()``. Direct calls return raw
            results without truncation.
        """
        parameters = {
            k: v for k, v in parameters.items() if k not in ("toolcall_reason", "_ctx")
        }
        validated_params = self.validate_parameters(parameters)
        if should_inject_context(self.callable):
            validated_params["_ctx"] = ctx if ctx is not None else ExecutionContext()
        return self.callable.call_sync(**validated_params)  # ty: ignore[unresolved-attribute]

    async def arun(
        self,
        parameters: dict[str, Any],
        *,
        ctx: ExecutionContext | None = None,
    ) -> Any:
        """Execute tool asynchronously.

        Delegates to ``callable.call_async()`` which handles sync/async
        callable transparency.  Exceptions propagate directly.

        Args:
            parameters: Input parameters for the tool.
            ctx: Optional execution context.  Passed to the tool as
                ``_ctx`` when the tool declares that parameter (a fresh
                context is created when omitted); otherwise ignored.

        Returns:
            The tool execution result.

        Raises:
            Exception: Any exception raised during validation or execution.

        Note:
            Result size truncation (via ``max_result_size``) is only applied
            when tools are executed through
            ``ToolRegistry.execute_tool_calls()``. Direct calls return raw
            results without truncation.
        """
        parameters = {
            k: v for k, v in parameters.items() if k not in ("toolcall_reason", "_ctx")
        }
        validated_params = self.validate_parameters(parameters)
        if should_inject_context(self.callable):
            validated_params["_ctx"] = ctx if ctx is not None else ExecutionContext()
        return await self.callable.call_async(**validated_params)  # ty: ignore[unresolved-attribute]

    def run_raw(self, parameters: dict[str, Any]) -> Any:
        """Deprecated alias for ``run()``.

        .. deprecated:: 0.12.0
            Use ``run()`` instead.  ``run_raw`` will be removed in a
            future version.
        """
        warnings.warn(
            "Tool.run_raw() is deprecated; use Tool.run() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.run(parameters)

    async def arun_raw(self, parameters: dict[str, Any]) -> Any:
        """Deprecated alias for ``arun()``.

        .. deprecated:: 0.12.0
            Use ``arun()`` instead.  ``arun_raw`` will be removed in a
            future version.
        """
        warnings.warn(
            "Tool.arun_raw() is deprecated; use Tool.arun() instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return await self.arun(parameters)

    def with_refreshed_at(self: _ToolT, timestamp: str) -> _ToolT:
        """Return a copy with ``last_refreshed_at`` updated."""
        return dataclasses.replace(
            self,
            metadata=dataclasses.replace(self.metadata, last_refreshed_at=timestamp),
        )

    def with_parameters(
        self: _ToolT,
        parameters: dict[str, Any],
        *,
        parameters_model: Any | None = None,
    ) -> _ToolT:
        """Return a copy with a new parameter schema and a recomputed hash.

        ``dataclasses.replace(tool, parameters=...)`` reuses the existing
        metadata, so the fingerprint would keep describing the old schema.
        This is the supported replacement path.

        The new copy validates its arguments only when a ``parameters_model``
        is supplied.  Without one, ``validate_parameters()`` is a pass-through:
        it neither checks types nor ``required`` nor unknown keys, so payloads
        that violate the published schema are accepted.  Dropping the old model
        is still the safe default, because it describes the old schema.

        Args:
            parameters: New JSON Schema, normally ``{"type": "object",
                "properties": {...}}``.
            parameters_model: Validation type for the new parameters.  The
                default ``None`` drops native validation, because the old
                model describes the old schema.  Pass
                ``self.parameters_model`` when the new schema is equivalent.

        Returns:
            A copy of the tool with the new schema and its hash.
        """
        if parameters_model is None and self.parameters_model is not None:
            warnings.warn(
                f"Tool '{self.name}' had a parameter validation model; "
                "with_parameters() drops it by default because it describes "
                "the old schema. Without a model, validate_parameters() is a "
                "pass-through and accepts payloads that violate the new "
                "schema. Pass parameters_model=... when the new schema is "
                "equivalent.",
                UserWarning,
                stacklevel=2,
            )
        normalized = self._normalize_parameters(copy.deepcopy(parameters))
        metadata = dataclasses.replace(
            self.metadata, schema_hash=compute_schema_hash(normalized)
        )
        return dataclasses.replace(
            self,
            parameters=normalized,
            parameters_model=parameters_model,
            metadata=metadata,
        )

    def requalify(
        self: _ToolT,
        namespace: str | None,
        sep: NameSeparator = "-",
    ) -> _ToolT:
        """Return a copy whose name is rebuilt from *namespace* and *method_name*.

        ``name`` is derived, never parsed: the unqualified name comes from
        :attr:`method_name` (falling back to the current name for tools built
        before that field existed), then it is recombined with *namespace* using
        *sep*.  Passing ``namespace=None`` drops the namespace and keeps only the
        method name.

        This is the primitive behind ``spinoff``, ``reduce_namespace`` and
        separator conversion during ``merge``.

        Args:
            namespace: Namespace to apply, or ``None`` to flatten.
            sep: Separator between namespace and method name.

        Returns:
            A copy with consistent ``name``, ``namespace`` and ``method_name``.
        """
        method_name = self.method_name or self._method_name_from_name(sep)
        if namespace:
            new_namespace: str | None = normalize_tool_name(namespace)
            new_name = f"{new_namespace}{sep}{method_name}"
        else:
            new_namespace = None
            new_name = method_name

        return dataclasses.replace(
            self,
            name=new_name,
            namespace=new_namespace,
            method_name=method_name,
        )

    def _method_name_from_name(self, sep: NameSeparator) -> str:
        """Recover the unqualified method name from ``name``.

        Prefers the namespace boundary, then either supported separator.  Only
        used for tools built without ``method_name``.  Names created through
        registration are normalized, so any separator in them is a namespace
        boundary; a hand-built tool whose literal name contains ``-`` or ``.``
        has no way to distinguish the two and will be split at the first one.
        """
        if self.namespace:
            for boundary in (
                f"{self.namespace}{sep}",
                f"{self.namespace}-",
                f"{self.namespace}.",
            ):
                if self.name.startswith(boundary):
                    return self.name[len(boundary) :]
        for boundary_sep in ("-", "."):
            if boundary_sep in self.name:
                return self.name.split(boundary_sep, 1)[1]
        return self.name

    def update_namespace(
        self: _ToolT,
        namespace: str | None,
        force: bool = False,
        sep: NameSeparator = "-",
    ) -> _ToolT:
        """Return a copy of the tool with an updated namespace.

        Names are always derived from ``namespace``, ``method_name`` and *sep*;
        the tool is never renamed by parsing its current name.  OpenAI requires
        function names to match ``^[a-zA-Z0-9_-]+$``; some other providers allow
        dot (``.``) as separator.

        If a namespace prefix already exists and *force* is ``True``, the
        existing namespace is replaced.  If *force* is ``False``, a tool that is
        already qualified is returned unchanged (both ``name`` and
        ``namespace`` are preserved).  A name containing either ``-`` or ``.``
        counts as already qualified; registration normalizes separators away, so
        this heuristic only affects hand-built ``Tool`` instances.  If no
        namespace exists, the new *namespace* is applied.

        Args:
            namespace: The new namespace to apply to the tool's name.
            force: If ``True``, forces the replacement of an existing
                namespace.  Defaults to ``False``.
            sep: Separator character between namespace and method name.

        Returns:
            A new ``Tool`` instance with the updated namespace.  Returns
            ``self`` unchanged when *namespace* is falsy or when *force* is
            ``False`` and the tool is already qualified.

        Example:
            ```python
            tool = Tool(name="example_tool", ...)
            tool = tool.update_namespace("new_namespace")
            tool.name  # 'new_namespace-example_tool'

            tool = Tool(name="old_namespace-example_tool", ...)
            tool = tool.update_namespace("new_namespace", force=False)
            tool.name  # 'old_namespace-example_tool'

            tool = Tool(name="old_namespace.example_tool", ...)
            tool = tool.update_namespace("new_namespace", force=True, sep=".")
            tool.name  # 'new_namespace.example_tool'
            ```
        """
        if not namespace:
            return self
        if not force and (self.namespace or any(s in self.name for s in ("-", "."))):
            return self

        new_name, new_method_name = qualify_name(
            self.name,
            namespace,
            sep,
            force=force,
            method_name=self.method_name,
        )

        return dataclasses.replace(
            self,
            name=new_name,
            namespace=normalize_tool_name(namespace),
            method_name=new_method_name,
        )


# Override frozen=True auto-generated __hash__ to keep Tool
# explicitly unhashable, consistent with pre-frozen behavior.
Tool.__hash__ = None  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
