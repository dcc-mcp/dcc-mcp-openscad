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

`validate_model` is asynchronous and its final result carries `diagnostics` and
`compiled_bytes`, not an artifact path: its temporary validation file is
removed. Inspect those diagnostics before moving on, and read an artifact path
only after `export_model` or `render_preview` has committed one.

A long call returns a pending envelope with a core job ID and a `core_poll`
descriptor naming the poll tool and its arguments. For example, a submitted
export returns:

```json
{"job_id": "<uuid>", "status": "pending",
 "core_poll": {"owner": "core", "tool": "jobs_get_status",
               "arguments": {"job_id": "<uuid>", "include_result": true}}}
```

Call the `core_poll.tool` built-in (`jobs_get_status` here) with the descriptor's
`arguments`:

```json
{"job_id": "<uuid>", "include_result": true}
```

Repeat the poll call from the descriptor until the job is terminal, then read
the artifact path from the final result. The `core_poll.tool` is a core
built-in, not an adapter tool: pass the `core_job_id` (not an adapter ID) to it,
and use `dccmcp call <tool-slug> --wait` when using the CLI, which follows the
descriptor for you.

A mutating tool re-reads its output and compares it with the byte size and
SHA-256 recorded after the write. This detects a missing artifact or a change
made after that record; it does not detect output OpenSCAD wrote incompletely
before the record, though content checks catch some of those cases (see
[`write-contract.md`](write-contract.md)).

Keep source and output paths under `DCC_MCP_OPENSCAD_ALLOWED_ROOTS`. Do not
send raw OpenSCAD command-line arguments or `-D` expressions through the tool
layer; encode parameters as JSON. For a direct service endpoint without the
gateway, `dcc-mcp-openscad doctor --json` checks only the local executable,
OpenSCAD runtime, and host version matrix; it does not probe the endpoint, so
it cannot detect a stopped service. No separate endpoint-readiness signal is
provided: confirm the endpoint is reachable before calling tools on it.
