# Public surface

Consumers (including Server and agent runtimes) should prefer
`toolregistry.api` for concrete entry points and `toolregistry.contracts.*`
for shared types and extension protocols. Existing imports remain supported.
The facade is re-exports only; implementation modules must not import it.

This first additive step preserves class identity, module paths (including
pickle compatibility), and execution behavior. Contracts currently re-export
existing definitions; moving dependency-light definitions and making package
initialization lazy are separate changes. Importing a contract is not yet
guaranteed to avoid loading the package's existing eager root imports.

SURFACE_VERSION starts at 1; bump it for incompatible changes in meaning or
removal, not additions. The existing public API diff tracks the new modules.
Semantic compatibility requires contract tests in addition to signature checks.
