"""Tool discovery mixin for ToolRegistry."""

from __future__ import annotations

import logging
import warnings
from contextlib import contextmanager
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, Literal, cast

from ..events import ChangeEvent, ChangeEventType
from ..llm.discovery import (
    TOOL_CALL_DEFERRED_NAME,
    TOOL_DISCOVERY_NAME,
    BASE_CALL_DEFERRED_DESCRIPTION,
    ToolDiscoveryTool,
    _BASE_DISCOVERY_DESCRIPTION,
)

if TYPE_CHECKING:
    from ..tools.tool import Tool
    from ..tool_registry import ToolRegistry

logger = logging.getLogger(__name__)

#: Change events that can move a tool in or out of the deferred set, and so
#: may change whether tool discovery has anything to retrieve.
_DISCOVERY_SYNC_EVENTS = frozenset(
    {
        ChangeEventType.REGISTER,
        ChangeEventType.UNREGISTER,
        ChangeEventType.REPLACE,
        ChangeEventType.OVERRIDE,
        ChangeEventType.ENABLE,
        ChangeEventType.DISABLE,
        ChangeEventType.METADATA_UPDATE,
        ChangeEventType.REFRESH_ALL,
    }
)


def _warn_if_discovery_options_differ(
    discoverer: ToolDiscoveryTool,
    field_weights: dict[str, float] | None,
    min_score_ratio: float | None,
    max_df_ratio: float | None,
) -> None:
    """Warn when a repeated ``enable_tool_discovery()`` asks for new settings.

    Discovery is enabled once per registry: the first call wins, so a caller
    that retunes through a second call would otherwise be silently ignored
    (#336).  Omitted options and values that match the live instance stay
    silent, so idempotent calls (config loaders, fixtures) do not warn.

    Args:
        discoverer: The discoverer already registered on the registry.
        field_weights: Field weights passed to the repeated call, if any.
        min_score_ratio: Score floor passed to the repeated call, if any.
        max_df_ratio: Document-frequency ratio passed to the repeated call,
            if any.
    """
    ignored: list[str] = []
    if field_weights is not None and field_weights != discoverer._field_weights:
        ignored.append("field_weights")
    if min_score_ratio is not None and min_score_ratio != discoverer._min_score_ratio:
        ignored.append(f"min_score_ratio={min_score_ratio!r}")
    if max_df_ratio is not None and max_df_ratio != discoverer._max_df_ratio:
        ignored.append(f"max_df_ratio={max_df_ratio!r}")
    if not ignored:
        return
    warnings.warn(
        "enable_tool_discovery() is already enabled and keeps its current "
        f"configuration; ignored: {', '.join(ignored)}. Call "
        "disable_tool_discovery() first to change it.",
        UserWarning,
        stacklevel=3,
    )


class DiscoveryMixin:
    """Mixin providing tool discovery toggling and deferred-set sync."""

    if TYPE_CHECKING:
        _tools: dict[str, Tool]
        _tool_discovery: ToolDiscoveryTool | None
        _tool_discovery_mode: Literal["auto", "on", "off"]
        _mutation_depth: int
        _discovery_sync_pending: bool
        _tool_discovery_sync_lock: Any

        def register(
            self,
            target: Any,
            *args: Any,
            **kwargs: Any,
        ) -> Any: ...

        def is_enabled(self, tool_name: str) -> bool: ...

        def _emit_change(self, event: ChangeEvent) -> None: ...

    # ============== Tool discovery toggle ==============
    @property
    def tool_discovery_mode(self) -> Literal["auto", "on", "off"]:
        """How tool discovery tracks the registry.

        ``"auto"`` (the default) keeps discovery on exactly while at least one
        enabled tool is deferred, so a model can always retrieve a tool the
        schema hides.  ``"on"`` and ``"off"`` are explicit choices that later
        registrations do not override; :meth:`enable_tool_discovery` and
        :meth:`disable_tool_discovery` set them.
        """
        return self._tool_discovery_mode

    def set_tool_discovery_mode(
        self, mode: Literal["auto", "on", "off"]
    ) -> ToolDiscoveryTool | None:
        """Choose how discovery is controlled and apply the choice at once.

        Args:
            mode: ``"auto"`` follows the deferred set, ``"on"`` keeps
                discovery enabled, ``"off"`` keeps it disabled.

        Returns:
            The :class:`ToolDiscoveryTool` when discovery is on afterwards,
            otherwise ``None``.

        Raises:
            ValueError: If *mode* is not ``"auto"``, ``"on"`` or ``"off"``.

        Example:
            ```python
            registry.set_tool_discovery_mode("auto")
            ```
        """
        if mode not in ("auto", "on", "off"):
            raise ValueError("tool discovery mode must be 'auto', 'on' or 'off'")
        self._tool_discovery_mode = mode
        # A request recorded under the previous mode must not fire later.
        self._discovery_sync_pending = False
        if mode == "on":
            return self._start_discovery()
        if mode == "off":
            self._stop_discovery()
            return None
        self._sync_tool_discovery()
        return self._tool_discovery

    def enable_tool_discovery(
        self,
        field_weights: dict[str, float] | None = None,
        min_score_ratio: float | None = None,
        max_df_ratio: float | None = None,
    ) -> ToolDiscoveryTool:
        """Enable tool discovery and register a discovery tool.

        Creates a :class:`ToolDiscoveryTool`, registers its
        :meth:`~ToolDiscoveryTool.discover` method as a callable tool
        named ``discover_tools``, and subscribes to registry change
        events for automatic index rebuilds.

        The discovery tool itself is never deferred (``defer=False``)
        so that LLMs always see it in the initial schema.

        Discovery is enabled once per registry.  A repeated call returns the
        existing :class:`~toolregistry.llm.discovery.ToolDiscoveryTool`
        unchanged; options that differ from its live configuration are
        reported with a :class:`UserWarning`.  Call
        :meth:`disable_tool_discovery` first to reconfigure.

        The call also pins :attr:`tool_discovery_mode` to ``"on"``: an
        operator who asked for discovery keeps it even when the last
        deferred tool goes away.  Use :meth:`set_tool_discovery_mode` with
        ``"auto"`` to follow the deferred set again.

        Args:
            field_weights: Optional per-field BM25F boost weights.
            min_score_ratio: Drop fuzzy hits scoring below this fraction of
                the best hit.  ``None`` uses
                :data:`~toolregistry.llm.discovery.DEFAULT_MIN_SCORE_RATIO`;
                ``0`` disables the floor.
            max_df_ratio: Drop query tokens present in at least this fraction
                of indexed tools.  ``None`` uses
                :data:`~toolregistry.llm.discovery.DEFAULT_MAX_DF_RATIO`;
                ``0`` disables the filter.

        Returns:
            The :class:`ToolDiscoveryTool` instance.
        """
        self._tool_discovery_mode = "on"
        return self._start_discovery(field_weights, min_score_ratio, max_df_ratio)

    def _start_discovery(
        self,
        field_weights: dict[str, float] | None = None,
        min_score_ratio: float | None = None,
        max_df_ratio: float | None = None,
    ) -> ToolDiscoveryTool:
        """Register the two discovery tools and start following changes."""
        from ..tools.tool import Tool, ToolMetadata

        if self._tool_discovery is not None:
            _warn_if_discovery_options_differ(
                self._tool_discovery,
                field_weights,
                min_score_ratio,
                max_df_ratio,
            )
            return self._tool_discovery

        # Detach the current map before adding the discovery tools.  A frame
        # that is iterating ``_tools`` keeps the snapshot it started with, so
        # this start cannot raise "dictionary changed size during iteration".
        # Only a start or stop pays for the copy; ordinary registration does
        # not, which keeps bulk registration linear.
        self._tools = dict(self._tools)

        options: dict[str, float] = {}
        if min_score_ratio is not None:
            options["min_score_ratio"] = min_score_ratio
        if max_df_ratio is not None:
            options["max_df_ratio"] = max_df_ratio
        discoverer = ToolDiscoveryTool(
            cast("ToolRegistry", self),
            field_weights=field_weights,
            **options,
        )

        discovery_tool = Tool.from_function(
            discoverer.discover,
            name=TOOL_DISCOVERY_NAME,
            description=_BASE_DISCOVERY_DESCRIPTION,
            metadata=ToolMetadata(
                defer=False,
                # A lookup over the local index: no side effects outside
                # the process, so hosts may auto-approve it (#280).
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            ),
        )
        self.register(discovery_tool)

        call_deferred_tool = Tool.from_function(
            discoverer.call_deferred,
            name=TOOL_CALL_DEFERRED_NAME,
            description=BASE_CALL_DEFERRED_DESCRIPTION,
            metadata=ToolMetadata(defer=False),
        )
        self.register(call_deferred_tool)

        # Sync description now that discover_tools is registered and deferred
        # tools are known.
        discoverer._sync_description()

        # The discoverer subscribes to registry changes itself, so it stays
        # in sync whether it was built here or directly (#334).  Every event
        # that changes the searchable set or an indexed field marks the index
        # stale instead of rebuilding per event, so a bulk change
        # (registering a remote source, disable_by_tags, profile
        # application) pays one rebuild at the next discover().
        self._tool_discovery = discoverer
        return discoverer

    @property
    def tool_discovery_enabled(self) -> bool:
        """Whether tool discovery is enabled.

        ``True`` once ``discover_tools`` and ``call_deferred`` are
        registered, until :meth:`disable_tool_discovery` removes them again.
        """
        return self._tool_discovery is not None

    def disable_tool_discovery(self) -> None:
        """Disable tool discovery and unregister the discovery tools.

        The mode is pinned to ``"off"``, so registering a deferred tool does
        not bring discovery back.  One ``UNREGISTER`` change event is emitted
        per removed tool: transports listen for it to refresh what they
        advertise (an MCP client receives ``tools/list_changed``).
        """
        self._tool_discovery_mode = "off"
        self._stop_discovery()

    def _stop_discovery(self) -> None:
        """Remove the discovery tools and stop following registry changes."""
        if self._tool_discovery is None:
            return

        # Detach the map before removing the discovery tools, for the same
        # reason as in ``_start_discovery``: an in-flight iteration keeps its
        # snapshot instead of seeing this pop.
        self._tools = dict(self._tools)

        # Close first: the discoverer listens to registry changes and must
        # not react to the removals below.
        self._tool_discovery.close()
        self._tool_discovery = None

        for name in (TOOL_DISCOVERY_NAME, TOOL_CALL_DEFERRED_NAME):
            if self._tools.pop(name, None) is not None:
                self._emit_change(
                    ChangeEvent(
                        event_type=ChangeEventType.UNREGISTER,
                        tool_name=name,
                        metadata={"source": "tool_discovery"},
                    )
                )

    def _has_enabled_deferred_tools(self) -> bool:
        """Whether any enabled tool is deferred."""
        for name, tool in self._tools.items():
            if name in (TOOL_DISCOVERY_NAME, TOOL_CALL_DEFERRED_NAME):
                continue
            metadata = tool.metadata
            if metadata is not None and metadata.defer and self.is_enabled(name):
                return True
        return False

    @contextmanager
    def _mutation(self) -> Iterator[None]:
        """Batch one registry mutation so auto-sync runs outside callbacks.

        Discovery reconciliation starts or stops discovery, and both write
        ``self._tools``.  Running that from inside a change callback could
        resize a map an enclosing frame is still iterating.  While a mutation
        is in progress the callback only marks reconciliation pending; the
        outermost mutation applies it once, after every event has been
        dispatched.

        ``_tools`` stays a private structure: this does not promise a stable
        view across mutations, only that a start or stop triggered by a
        callback never mutates the map an in-flight iteration is reading.

        Nested mutations are counted, so a registration that runs hooks or
        integrations which mutate again still reconciles once at the end.
        """
        self._mutation_depth += 1
        try:
            yield
        finally:
            self._mutation_depth -= 1
            if self._mutation_depth == 0 and self._discovery_sync_pending:
                self._apply_tool_discovery_sync()

    def _sync_tool_discovery(self, event: ChangeEvent | None = None) -> None:
        """Request a discovery/deferred-set reconciliation in ``auto`` mode.

        Runs as a change callback.  Inside a mutation it only records the
        request; :meth:`_mutation` applies it once the outermost mutation
        finishes.  Elsewhere it reconciles immediately.
        """
        if self._tool_discovery_mode != "auto":
            return
        if event is not None and event.event_type not in _DISCOVERY_SYNC_EVENTS:
            return
        if self._mutation_depth > 0:
            self._discovery_sync_pending = True
            return
        self._apply_tool_discovery_sync()

    def _apply_tool_discovery_sync(self) -> None:
        """Reconcile discovery with the deferred set, at most once per batch."""
        if self._tool_discovery_mode != "auto":
            # A mode change inside the batch wins: the request was recorded
            # while ``auto`` was in force and must not undo it now.
            self._discovery_sync_pending = False
            return
        if not self._tool_discovery_sync_lock.acquire(blocking=False):
            # Another reconciliation is already running.  This request is
            # dropped, which only matters to a caller mutating from several
            # threads; the registry does not support concurrent mutation.
            return
        try:
            self._discovery_sync_pending = False
            if self._has_enabled_deferred_tools():
                if self._tool_discovery is None:
                    self._start_discovery()
            elif self._tool_discovery is not None:
                self._stop_discovery()
        except Exception:  # noqa: BLE001 - never break a registry mutation
            logger.warning("tool discovery auto-sync failed", exc_info=True)
        finally:
            # Nested registrations see the lock held and re-set the flag;
            # this pass already reconciled the state they would have seen.
            self._discovery_sync_pending = False
            self._tool_discovery_sync_lock.release()
