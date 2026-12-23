# Helper Classes

Utility classes and helper functions that support the core functionality of the ToolRegistry library.

## Parameter Models

Parameter validation and schema generation for tool functions. `ArgModelBase` dynamically creates Pydantic models from function signatures for runtime argument validation.

The v0.21.0 alias `toolregistry.parameter_models` is deprecated, emits
`DeprecationWarning`, and will be removed in 0.23.

::: toolregistry.tools.parameter_models
    options:
        show_source: true
        show_root_heading: true
        show_root_toc_entry: false

## Utilities

`toolregistry.utils` is the compatibility surface: it re-exports every helper
that downstream packages import, so existing imports keep working. The
implementations live next to their concern: tool-name normalization and the
registration filter in `toolregistry.tools.names`, base-URL HTTP clients and
`HttpClientConfig` in `toolregistry.transport.http`, and tool-result encoding in
`toolregistry.executor.serialisation`.

The admin panel's Python-source preview lists only functions defined in the
module. Because `toolregistry.utils` is now a compatibility surface,
previewing it no longer lists the moved functions; register those from
`toolregistry.tools.names`, `toolregistry.transport.http` or
`toolregistry.executor.serialisation`.

::: toolregistry.utils
    options:
        show_source: true
        show_root_heading: true
        show_root_toc_entry: false
