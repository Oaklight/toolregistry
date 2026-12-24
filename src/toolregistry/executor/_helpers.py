"""Shared helpers for executor backends — zero toolregistry imports."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

from ._types import ExecutionContext


def _unwrap_fn(fn: Callable) -> Callable:
    """Unwrap a tool wrapper to get the underlying function.

    Looks for a ``.fn`` attribute (used by ``_FunctionToolWrapper`` and
    similar wrappers) without importing any toolregistry types.
    """
    return getattr(fn, "fn", fn)


def should_inject_context(fn: Callable) -> bool:
    """Check if ``fn`` has a parameter named ``_ctx`` for context injection.

    If *fn* is a tool wrapper with a ``.fn`` attribute, the inner
    function's signature is inspected instead.

    A callable that carries an ``_accepts_ctx`` attribute (see
    :func:`make_submit_fn`) answers from that attribute instead.

    Args:
        fn: The callable to inspect.

    Returns:
        True if the function accepts a ``_ctx`` parameter typed as
        (or compatible with) ``ExecutionContext``.
    """
    marker = getattr(fn, "_accepts_ctx", None)
    if marker is not None:
        # A submit thunk decides for the tool it wraps.
        return bool(marker)
    try:
        fn = _unwrap_fn(fn)
        sig = inspect.signature(fn)
        if "_ctx" not in sig.parameters:
            return False
        param = sig.parameters["_ctx"]
        annotation = param.annotation
        if annotation is inspect.Parameter.empty:
            return True  # name match is sufficient if untyped
        if annotation is ExecutionContext:
            return True
        # Handle string annotations (from __future__ import annotations)
        if isinstance(annotation, str) and "ExecutionContext" in annotation:
            return True
        return False
    except (ValueError, TypeError):
        return False


def make_submit_fn(
    run: Callable[..., Any],
    accepts_ctx: bool,
) -> Callable[..., Any]:
    """Wrap *run* in a thunk the backends can inject ``_ctx`` into.

    Backends decide injection from the signature of the callable they are
    given.  A registry hands them a thunk over ``Tool.run``/``Tool.arun``,
    so the thunk reports on behalf of the wrapped tool and forwards the
    context as ``ctx=``.

    Args:
        run: A callable taking ``(parameters, *, ctx=None)``, normally
            ``Tool.run`` or ``Tool.arun``.
        accepts_ctx: Whether the underlying tool declares ``_ctx``.

    Returns:
        A callable taking keyword arguments plus an optional ``_ctx``.
    """

    def submit_fn(_ctx: ExecutionContext | None = None, **kwargs: Any) -> Any:
        return run(kwargs, ctx=_ctx)

    setattr(submit_fn, "_accepts_ctx", accepts_ctx)
    return submit_fn
