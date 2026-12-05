# Agent workflow

This standalone adapter has no embedded GUI session. The official `dccmcp` CLI
through the shared gateway is the standard control path; the wheel lifecycle
commands prepare and verify the Python service that the gateway launches. See
the [README standard install section](../README.md#standard-install-and-enablement)
for CLI installation and discovery.

The typed pipeline tools are:

1. `inspect_source` returns the module, function, variable, and include/use
   surface of an OpenSCAD source file without executing it.
2. `validate_model` applies JSON scalar or array parameters and returns
   structured diagnostics.
3. `export_model` writes a bounded geometry artifact; `render_preview` writes a
   bounded PNG preview.

Long calls return a pending envelope with a core job ID and a `core_poll`
descriptor naming the built-in poll tool and its arguments. Follow that
descriptor until the job is terminal, then read the artifact path from the
final result. A mutating tool re-reads its output and reports the byte size and
SHA-256 so a missing or partial write is an explicit error rather than a
success.

Keep source and output paths under `DCC_MCP_OPENSCAD_ALLOWED_ROOTS`. Do not
send raw OpenSCAD command-line arguments or `-D` expressions through the tool
layer; encode parameters as JSON. For a direct service endpoint without the
gateway, check readiness with `dcc-mcp-openscad doctor --json` before calling
the tools.
