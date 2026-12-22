"""Tool metadata, tags, and metadata declaration decorators."""

import copy
import dataclasses
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, TypeVar

from ._validation import HINT_METADATA_FIELDS, validate_metadata_field


#: Types whose values cannot be mutated, so a copy may share them safely.
_IMMUTABLE_METADATA_TYPES = (
    str,
    bytes,
    int,
    float,
    complex,
    bool,
    type(None),
    Enum,
)


def _copy_extra(extra: dict[str, Any]) -> dict[str, Any]:
    """Copy a metadata ``extra`` mapping, isolating every copyable value.

    Containers and opaque objects are deep-copied one value at a time, so a
    single value that cannot be copied (a lock, a generator, a module) does
    not leave its copyable siblings shared with the caller.  Immutable
    scalars are shared, since sharing them cannot leak a mutation.
    An uncopyable value is kept by reference and reported with a warning:
    the copy is still isolated except for that value.

    Args:
        extra: The mapping supplied by the caller.

    Returns:
        An independent mapping, except for values that cannot be copied.
    """
    copied: dict[str, Any] = {}
    uncopyable: set[str] = set()
    for key, value in extra.items():
        if isinstance(value, _IMMUTABLE_METADATA_TYPES):
            copied[key] = value
            continue
        try:
            copied[key] = copy.deepcopy(value)
        except (TypeError, copy.Error):
            copied[key] = value
            uncopyable.add(type(value).__name__)
    if uncopyable:
        warnings.warn(
            "ToolMetadata.extra holds value(s) that cannot be deep-copied "
            f"({', '.join(sorted(uncopyable))}); they are shared with the "
            "caller, so mutations through the original remain visible.",
            UserWarning,
            # _copy_extra -> __post_init__ -> generated __init__ -> caller.
            stacklevel=4,
        )
    return copied


class ToolTag(str, Enum):
    """Predefined tags for common tool characteristics.

    Inherits from ``str`` so that ``ToolTag.READ_ONLY == "read_only"`` is
    ``True``, making serialization and comparison with custom string tags
    seamless.
    """

    READ_ONLY = "read_only"
    DESTRUCTIVE = "destructive"
    NETWORK = "network"
    FILE_SYSTEM = "file_system"
    SLOW = "slow"
    PRIVILEGED = "privileged"


@dataclass(frozen=True)
class ToolMetadata:
    """Behavioral and classification metadata for a Tool.

    Note:
        Frozen semantics are shallow: field reassignment is prevented, but
        the containers (``tags``, ``custom_tags``, ``extra``) are still
        mutable.  They are copied on construction, so a
        ``dataclasses.replace`` copy never shares them with the original.
        Each value in ``extra`` is deep-copied on its own, so nested
        containers are isolated too; immutable scalars are shared, and a
        value that cannot be deep-copied (a lock, a generator, a module) is
        kept by reference and reported with a ``UserWarning``.
        In-place mutation of a live instance remains unsupported because it
        bypasses change events; use
        :meth:`ToolRegistry.update_tool_metadata` (or
        ``update_namespace_metadata``) to change metadata on a registered
        tool.

    Attributes:
        is_async: Whether the tool requires async execution.
        is_concurrency_safe: Whether the tool can be run concurrently.
        timeout: Per-call timeout in seconds. None means no limit.
        locality: Execution location requirement. ``"local"`` for tools that
            must run on the user's machine (e.g. file-system, shell),
            ``"remote"`` for tools best served by a remote server
            (e.g. web search), ``"any"`` (default) for location-agnostic tools.
        max_result_size: Maximum result size in characters. When a tool's
            result exceeds this limit, it is automatically truncated. The
            full output is stored in a private per-run directory only when
            the registry enables ``persist_large_results``; otherwise
            nothing is written. Only effective when executed through
            ``ToolRegistry.execute_tool_calls()``. ``None`` means no
            tool-specific limit; the registry default
            (:data:`toolregistry.llm.truncation.DEFAULT_MAX_RESULT_SIZE`)
            still applies unless the registry was built with
            ``default_max_result_size=None``.
        max_result_tokens: Maximum result size in tokens. Converted to
            characters with a fixed 4-characters-per-token estimate (see
            :data:`toolregistry.llm.truncation.CHARS_PER_TOKEN`); this is an
            order-of-magnitude guard, not a tokenizer. When both this and
            :attr:`max_result_size` are set, the smaller effective limit
            wins. ``None`` means no tool-specific token limit; the registry
            default still applies. Appended last so positional
            construction of this dataclass keeps working.
        unresolved_parameters: Names of parameters whose annotation could
            not be resolved to a schema (or resolved to a type with no
            JSON Schema rendering), so their published schema is
            unconstrained. Empty when every parameter has a schema.
            Appended last for the same positional-construction reason.
        tags: Predefined tags from ToolTag enum.
        custom_tags: User-defined free-form string tags.
        source: Origin of the tool (e.g. ``"native"``, ``"mcp"``,
            ``"openapi"``, ``"langchain"``).
        source_detail: Extra detail about the tool's origin (e.g. a
            transport URI, spec URL, or class name).
        schema_hash: SHA-256 hex digest of the canonical JSON Schema for
            the tool's parameters.  Computed at registration time and
            updated on refresh.  A value supplied on construction is kept
            verbatim, even when it does not match the parameters: that is an
            operator pin, and the mismatched fingerprint is then reported as
            given.  :meth:`Tool.with_parameters` recomputes it.
        last_refreshed_at: ISO 8601 timestamp of the most recent
            successful refresh, or empty string for tools that have
            never been refreshed.
        extra: Arbitrary key-value pairs for application-specific use.
    """

    is_async: bool = False
    is_concurrency_safe: bool = True
    timeout: float | None = None
    locality: Literal["local", "remote", "any"] = "any"
    max_result_size: int | None = None

    tags: set[ToolTag] = field(default_factory=set)
    custom_tags: set[str] = field(default_factory=set)

    source: str = "native"
    """Origin of the tool.

    Indicates which integration registered the tool.  Standard values:
    ``"native"``, ``"mcp"``, ``"openapi"``, ``"langchain"``.
    """

    source_detail: str = ""
    """Extra detail about the tool's origin.

    Free-form string providing additional context about where the tool
    came from, e.g. a transport URI for MCP tools, a spec URL for
    OpenAPI tools, or a class name for LangChain tools.
    """

    schema_hash: str = ""
    """SHA-256 hex digest of the canonical ``Tool.parameters`` JSON Schema.

    Computed at registration time and updated on refresh.  Enables
    fast equality checks (compare hashes) instead of deep dict
    comparison, and lets consumers detect schema changes without
    inspecting the full schema.

    If set before ``Tool.__init__`` runs, the value is trusted and kept,
    but a value that disagrees with the normalized parameters emits a
    ``UserWarning``: it does not describe the schema on this tool.  Prefer
    :meth:`Tool.with_parameters` when replacing a schema.
    """

    last_refreshed_at: str = ""
    """ISO 8601 timestamp of the last successful refresh.

    Empty string for tools that have never been refreshed (i.e.
    registered but never had ``refresh()`` called).  Set even when
    the refresh found no changes — "I checked and it's current"
    is valid freshness information.
    """

    extra: dict[str, Any] = field(default_factory=dict)

    defer: bool = False
    """Whether this tool should be deferred from the initial prompt.

    When ``True``, the tool's schema is excluded from the initial
    tool list sent to the LLM.  The LLM can discover it via
    ``ToolDiscoveryTool`` and have the schema injected on demand.
    """

    search_hint: str = ""
    """Free-form keywords to improve tool discoverability.

    Indexed by ``ToolDiscoveryTool`` alongside the tool's name,
    description, and tags.  Use this to add synonyms, related
    concepts, or domain-specific terms, e.g.
    ``"jupyter notebook ipynb cell"``.
    """

    think_augment: bool | None = None
    """Control thought-augmented tool calling for this tool.

    - ``None`` (default): follow the registry-level setting.
    - ``True``: always inject a ``toolcall_reason`` property into this
      tool's schema, regardless of the registry setting.
    - ``False``: never inject ``toolcall_reason`` into this tool's schema.

    Reference: https://arxiv.org/abs/2601.18282
    """

    natural_backend: Literal["inline", "thread", "process"] | None = None
    """Preferred execution backend for this tool.

    Resolved by ``ToolRegistry`` when no explicit ``execution_mode`` is
    given by the caller. ``None`` (default) means the registry chooses:
    single-tool ``invoke``/``ainvoke`` default to the inline backend,
    while ``execute_tool_calls`` uses the registry's default mode.

    Integration tools that are already isolated (MCP servers, remote
    HTTP APIs) set this to ``"inline"`` because pooling or pickling
    their transport would be wrong or impossible.
    """

    title: str | None = None
    """Human-readable display title for the tool.

    ``None`` (default) means no title was declared.  When set, transports
    may surface it to hosts as a display name distinct from the
    machine-readable ``name``.
    """

    read_only_hint: bool | None = None
    """Whether the tool only reads data and has no side effects.

    Tri-state: ``None`` (default) means *unset / unknown* — the tool makes
    no claim.  ``True`` and ``False`` are explicit declarations and stay
    distinguishable from ``None``.  When unset, the value is derived from
    :attr:`tags` (``ToolTag.READ_ONLY`` → ``True``) by
    :attr:`execution_hints`; an explicit value always wins over the tag.
    Resolving ``True`` also resolves an unset :attr:`destructive_hint` to
    ``False`` (see :attr:`execution_hints`).

    Maps to the MCP ``readOnlyHint`` annotation (MCP 2025-06-18), whose
    protocol default is ``false``.  Because a host may treat an absent
    hint as write-capable, emitting ``True`` for known read-only tools
    avoids a per-call approval prompt.
    """

    destructive_hint: bool | None = None
    """Whether the tool may perform destructive or irreversible updates.

    Tri-state, same contract as :attr:`read_only_hint`.  When unset, the
    value is derived from :attr:`tags` (``ToolTag.DESTRUCTIVE`` →
    ``True``), and to ``False`` when :attr:`read_only_hint` resolves
    ``True`` and nothing marks the tool destructive.

    Maps to the MCP ``destructiveHint`` annotation (MCP 2025-06-18),
    whose protocol default is ``true``.  ``None`` here means *unset*, not
    ``False``, so the transport adapter decides whether to emit it.
    """

    idempotent_hint: bool | None = None
    """Whether repeating the call with identical arguments has no
    additional effect.

    Tri-state, same contract as :attr:`read_only_hint`.  Not derived from
    tags — a ``FILE_SYSTEM`` or ``NETWORK`` tag does not imply
    idempotency.

    Maps to the MCP ``idempotentHint`` annotation (MCP 2025-06-18).
    """

    open_world_hint: bool | None = None
    """Whether the tool interacts with an open, external world (for
    example the public web) rather than a closed local domain.

    Tri-state, same contract as :attr:`read_only_hint`.  Not derived from
    tags — a ``NETWORK`` tag does not by itself imply an open world.

    Maps to the MCP ``openWorldHint`` annotation (MCP 2025-06-18), whose
    protocol default is ``true``.
    """

    max_result_tokens: int | None = None
    """Maximum result size in tokens.

    Converted to characters with
    :data:`toolregistry.llm.truncation.CHARS_PER_TOKEN` — a fixed estimate
    of 4 characters per token, not a tokenizer.  When
    :attr:`max_result_size` is also set, the smaller effective limit wins.
    ``None`` means no limit.  Declared last so positional construction of
    this dataclass keeps working.
    """

    unresolved_parameters: tuple[str, ...] = ()
    """Parameters whose annotation could not be resolved to a schema.

    This covers an annotation that cannot be evaluated (a function-local
    type name, or an ``Annotated``/``Field`` pair defined inside the
    enclosing function) and one that evaluates but has no JSON Schema
    rendering.  Registration still succeeds and emits a ``UserWarning``,
    but the parameter is published with an unconstrained schema.  This
    tuple names those parameters, so a server can report the degradation
    instead of presenting the empty schema as the contract.  Empty when
    every parameter has a schema.  Declared last so positional
    construction of this dataclass keeps working.
    """

    _VALID_LOCALITY = {"local", "remote", "any"}
    _VALID_BACKEND = {"inline", "thread", "process", None}

    def __post_init__(self) -> None:
        # Frozen only prevents rebinding.  Copy the mutable containers so
        # every constructed instance -- including every dataclasses.replace
        # copy and the caller's input containers -- owns its own data.
        object.__setattr__(self, "tags", set(self.tags))
        object.__setattr__(self, "custom_tags", set(self.custom_tags))
        object.__setattr__(self, "extra", _copy_extra(self.extra))
        if self.locality not in self._VALID_LOCALITY:
            raise ValueError(
                f"Invalid locality {self.locality!r}, "
                f"must be one of {self._VALID_LOCALITY}"
            )
        if self.natural_backend not in self._VALID_BACKEND:
            raise ValueError(
                f"Invalid natural_backend {self.natural_backend!r}, "
                f"must be one of {self._VALID_BACKEND}"
            )
        if self.max_result_size is not None and (
            isinstance(self.max_result_size, bool)
            or not isinstance(self.max_result_size, int)
            or self.max_result_size < 0
        ):
            raise ValueError(
                f"Invalid max_result_size {self.max_result_size!r}, "
                "must be a non-negative integer or None"
            )
        if self.max_result_tokens is not None and (
            isinstance(self.max_result_tokens, bool)
            or not isinstance(self.max_result_tokens, int)
            or self.max_result_tokens < 0
        ):
            raise ValueError(
                f"Invalid max_result_tokens {self.max_result_tokens!r}, "
                "must be a non-negative integer or None"
            )
        for field_name in HINT_METADATA_FIELDS:
            validate_metadata_field(field_name, getattr(self, field_name))
        self._warn_if_contradictory_hints()

    @property
    def all_tags(self) -> set[str]:
        """Union of predefined and custom tags (all as str)."""
        return {
            t if isinstance(t, str) else t.value for t in self.tags
        } | self.custom_tags

    @property
    def execution_hints(self) -> dict[str, bool]:
        """Resolved execution hints, including tag-derived defaults.

        Returns only the hints that are actually determined, keyed by the
        snake_case :class:`ToolMetadata` field names.  A hint that is
        absent from the result is *unset* and must be distinguished from
        one explicitly set to ``False``.

        Derivation lives here and nowhere else.  An unset ``read_only_hint``
        resolves to ``True`` when ``ToolTag.READ_ONLY`` is present.  An
        unset ``destructive_hint`` resolves to ``True`` when
        ``ToolTag.DESTRUCTIVE`` is present, and to ``False`` when
        ``read_only_hint`` resolves to ``True`` with no destructive signal
        (tag or explicit value): MCP defaults ``destructiveHint`` to
        ``true``, so a read-only tool that left it unset would emit the
        contradictory pair ``readOnlyHint=true`` / ``destructiveHint=true``.
        An explicit field value always wins over the tag and over the
        derived complement.  ``idempotent_hint`` and ``open_world_hint``
        are never derived.

        The result is transport-neutral: the keys are core field names and
        map 1:1 onto protocol annotation names, so a transport (for example
        an MCP server adapter) can carry them straight onto
        ``readOnlyHint``, ``destructiveHint``, ``idempotentHint`` and
        ``openWorldHint``.  :attr:`title` is a display name rather than a
        hint and is exposed separately, not through this mapping.

        ``read_only_hint`` and ``destructive_hint`` are independent: the
        MCP hints do not override one another, and a tool that resolves
        both to ``True`` is self-contradictory.  That combination emits a
        :class:`UserWarning` when the metadata is built — after the
        complement rule above, it can only arise from an explicit
        ``destructive_hint=True`` alongside a read-only resolution.  See
        :meth:`_warn_if_contradictory_hints`.

        Warning:
            This mapping includes values derived from policy tags.  A tag
            chosen to drive local permission rules (``ALLOW_READONLY``) or a
            deployment profile therefore appears here as a client-facing
            claim.  Transports that publish hints should use
            :attr:`declared_execution_hints` unless the operator explicitly
            opts in to tag-derived claims.

        Returns:
            Mapping of hint name to boolean value; empty when nothing is
            set.
        """
        hints: dict[str, bool] = {}

        read_only = self.read_only_hint
        if read_only is None and ToolTag.READ_ONLY in self.tags:
            read_only = True
        if read_only is not None:
            hints["read_only_hint"] = read_only

        destructive = self.destructive_hint
        if destructive is None and ToolTag.DESTRUCTIVE in self.tags:
            destructive = True
        if destructive is None and read_only:
            # MCP defaults ``destructiveHint`` to true, so a read-only tool
            # that left it unset would ship readOnlyHint=true next to
            # destructiveHint=true.  Fill the unset case with False; an
            # explicit value (or a DESTRUCTIVE tag) still wins.
            destructive = False
        if destructive is not None:
            hints["destructive_hint"] = destructive

        if self.idempotent_hint is not None:
            hints["idempotent_hint"] = self.idempotent_hint
        if self.open_world_hint is not None:
            hints["open_world_hint"] = self.open_world_hint
        return hints

    @property
    def declared_execution_hints(self) -> dict[str, bool]:
        """Execution hints built only from explicit declarations.

        Unlike :attr:`execution_hints`, this never derives a hint from a
        :class:`ToolTag`.  A tool tagged ``READ_ONLY`` for permission policy
        but with no explicit ``read_only_hint`` returns an empty mapping, so a
        transport can publish "no claim" (absent annotations) instead of
        either guessing or asserting a value nobody checked.

        The one complement kept is ``destructive_hint=False`` when
        ``read_only_hint`` was explicitly declared ``True``.  That follows
        from a claim the caller made, not from a tag, and avoids shipping
        ``readOnlyHint=true`` next to the protocol default
        ``destructiveHint=true``.

        Returns:
            Mapping of hint name to explicitly declared boolean; empty when
            nothing was declared.
        """
        hints: dict[str, bool] = {}
        if self.read_only_hint is not None:
            hints["read_only_hint"] = self.read_only_hint
        if self.destructive_hint is not None:
            hints["destructive_hint"] = self.destructive_hint
        elif self.read_only_hint is True:
            # MCP defaults ``destructiveHint`` to true; the complement is
            # implied by an explicit read-only claim.
            hints["destructive_hint"] = False
        if self.idempotent_hint is not None:
            hints["idempotent_hint"] = self.idempotent_hint
        if self.open_world_hint is not None:
            hints["open_world_hint"] = self.open_world_hint
        return hints

    def _warn_if_contradictory_hints(self) -> None:
        """Warn when a tool declares itself both read-only and destructive.

        The two MCP hints are independent, so resolving both to ``True`` is
        not protocol-illegal, but a host that trusts ``readOnlyHint`` to
        skip a confirmation prompt would also skip it for a tool that
        declares itself destructive.

        Called once per metadata instance from :meth:`__post_init__`, which
        is the single choke point for both direct construction and every
        ``dataclasses.replace``-based mutation (runtime updates,
        ``apply_metadata_config``, ``model_copy``).  Reading
        :attr:`execution_hints` never warns.
        """
        hints = self.execution_hints
        if hints.get("read_only_hint") and hints.get("destructive_hint"):
            warnings.warn(
                "ToolMetadata resolves both read_only_hint=True and "
                "destructive_hint=True. These MCP hints are independent and "
                "neither overrides the other, but a host that trusts "
                "readOnlyHint to skip a confirmation prompt may skip it for a "
                "destructive tool.",
                UserWarning,
                stacklevel=2,
            )

    def model_dump(self) -> dict[str, Any]:
        """Serialize to dict. Backward-compatible alias."""
        return dataclasses.asdict(self)

    def model_copy(self, *, update: dict[str, Any] | None = None) -> "ToolMetadata":
        """Clone with optional field overrides. Backward-compatible alias."""
        return dataclasses.replace(self, **(update or {}))


# Override frozen=True auto-generated __hash__ to keep ToolMetadata
# explicitly unhashable, consistent with pre-frozen behavior.
ToolMetadata.__hash__ = None  # type: ignore[assignment]  # ty: ignore[invalid-assignment]

#: Metadata fields the registration pipeline owns.  A ``@tool_metadata``
#: declaration may not set them: ``is_async`` is detected from the function,
#: and the source/schema fields describe where a tool came from rather than
#: what it is.
_PIPELINE_METADATA_FIELDS: frozenset[str] = frozenset(
    {"is_async", "source", "source_detail", "schema_hash", "last_refreshed_at"}
)

#: Fields a ``@tool_metadata`` decorator may declare.
DECLARABLE_TOOL_METADATA_FIELDS: frozenset[str] = (
    frozenset(f.name for f in dataclasses.fields(ToolMetadata))
    - _PIPELINE_METADATA_FIELDS
)


def _field_default(f: dataclasses.Field[Any]) -> Any:
    """Return the default value a dataclass field would take."""
    if f.default is not dataclasses.MISSING:
        return f.default
    factory = f.default_factory
    if factory is dataclasses.MISSING:
        raise RuntimeError(f"field {f.name!r} has no default")
    return factory()


#: Default value of every :class:`ToolMetadata` field, used to tell a field
#: an explicit ``metadata=`` argument left unset from one it chose.
_TOOL_METADATA_DEFAULTS: dict[str, Any] = {
    f.name: _field_default(f) for f in dataclasses.fields(ToolMetadata)
}

#: Function attribute holding the stacked ``@tool_metadata`` declarations.
_TOOL_METADATA_ATTR = "__tool_metadata__"

_F = TypeVar("_F", bound=Callable[..., Any])


def tool_metadata(**fields: Any) -> Callable[[_F], _F]:
    """Declare :class:`ToolMetadata` values on a tool function.

    The declaration lives on the function (``__tool_metadata__``), so class
    registration picks it up without a separate scan: bound methods delegate
    attribute access to the underlying function.  :meth:`Tool.from_function`
    applies it when it builds the tool.

    Args:
        **fields: Any declarable :class:`ToolMetadata` field, for example
            ``tags={"read_only"}``, ``defer=True``, ``title="Web Search"``
            or ``read_only_hint=True``.  ``is_async``, ``source``,
            ``source_detail``, ``schema_hash`` and ``last_refreshed_at`` are
            owned by the registration pipeline and cannot be declared.

    Returns:
        A decorator that stores the declaration and returns the function
        unchanged.

    Raises:
        TypeError: If a field is not part of :class:`ToolMetadata`, is owned
            by the registration pipeline, or the decorated object does not
            accept attributes.

    Example:
        ```python
        from toolregistry import tool_metadata

        class Search:
            @staticmethod
            @tool_metadata(defer=True, tags={"network"}, read_only_hint=True)
            def web_search(query: str) -> list[str]:
                ...
        ```

    Note:
        Stacking decorators merges the declarations; the outer decorator
        wins on a conflict.  An explicit ``metadata=`` argument passed to
        :meth:`Tool.from_function` wins over the declaration: the decorator
        fills only the fields that argument left at their dataclass default.
        A boolean field whose default is ``False`` therefore cannot be held
        at ``False`` against a decorator that declares ``True``; do not
        declare that field in that case.

        ``functools.wraps`` keeps the declaration, because it copies the
        wrapped function's ``__dict__`` onto the wrapper.  A helper that
        builds a *new* function object instead (for example
        ``types.FunctionType`` with a narrowed ``inspect.Signature``, or a
        function that binds a literal argument) drops it.  Such helpers must
        call :func:`copy_tool_metadata` on the function they return:

        ```python
        import functools

        from toolregistry import copy_tool_metadata, tool_metadata

        @tool_metadata(read_only_hint=True)
        def convert(value: float, unit: str) -> float:
            ...

        def bind_unit(func, unit):
            def bound(value: float) -> float:
                return func(value, unit)

            return copy_tool_metadata(func, bound)

        to_meters = bind_unit(convert, "m")  # still read_only_hint=True

        @functools.wraps(convert)  # keeps the declaration on its own
        def logged(value: float, unit: str) -> float:
            return convert(value, unit)
        ```
    """
    unknown = set(fields) - DECLARABLE_TOOL_METADATA_FIELDS
    if unknown:
        raise TypeError(
            "Cannot declare tool metadata field(s): "
            + ", ".join(sorted(unknown))
            + ". Declarable fields are: "
            + ", ".join(sorted(DECLARABLE_TOOL_METADATA_FIELDS))
        )
    declared = dict(fields)

    def decorator(func: _F) -> _F:
        existing = getattr(func, _TOOL_METADATA_ATTR, None)
        merged = {**(existing or {}), **declared}
        try:
            setattr(func, _TOOL_METADATA_ATTR, merged)
        except (AttributeError, TypeError) as exc:
            raise TypeError(
                "tool_metadata can only decorate a function or method"
            ) from exc
        return func

    return decorator


def copy_tool_metadata(source: Callable[..., Any], target: _F) -> _F:
    """Copy the ``@tool_metadata`` declaration of *source* onto *target*.

    Use this in any wrapper that returns a new function object rather than
    one produced by ``functools.wraps`` (which already keeps the
    declaration).  See :func:`tool_metadata` for an example.

    The declaration is merged into whatever *target* already declares, and
    *source* wins on a conflict, as if *source*'s ``@tool_metadata`` were
    stacked on top of *target*.  If *source* declares nothing, *target* is
    left unchanged.

    Args:
        source: The function whose declaration should be preserved.
        target: The new function object, usually the wrapper being returned.

    Returns:
        *target*, so the call can be used as the wrapper's return value.

    Raises:
        TypeError: If *target* does not accept attributes.
    """
    declared = _declared_tool_metadata(source)
    if not declared:
        return target
    return tool_metadata(**declared)(target)


def _declared_tool_metadata(func: Callable[..., Any]) -> dict[str, Any]:
    """Return the metadata declared on *func*, limited to declarable fields."""
    declared = getattr(func, _TOOL_METADATA_ATTR, None)
    if not isinstance(declared, dict):
        return {}
    return {
        name: value
        for name, value in declared.items()
        if name in DECLARABLE_TOOL_METADATA_FIELDS
    }


def _merge_declared_metadata(
    metadata: ToolMetadata, declared: dict[str, Any]
) -> ToolMetadata:
    """Fill every field *metadata* left at its default from *declared*."""
    if not declared:
        return metadata
    updates = {
        name: value
        for name, value in declared.items()
        if getattr(metadata, name) == _TOOL_METADATA_DEFAULTS[name]
    }
    if not updates:
        return metadata
    return dataclasses.replace(metadata, **updates)
