# Agent workflow

This standalone adapter has no embedded GUI session. The official `dccmcp` CLI
through the shared gateway is the standard control path; the wheel lifecycle
commands prepare and verify the Python service that the gateway launches. See
the [README standard install section](../README.md#standard-install-and-enablement)
for CLI installation and discovery.

The typed pipeline tools are:

1. `write_model_source` creates a new self-contained `.scad` source file when
   none exists yet. It never replaces an existing file; see
   [`source-authoring.md`](source-authoring.md) for its path, size, and
   reference constraints.
2. `inspect_source` returns the module, function, variable, and include/use
   surface of an OpenSCAD source file without executing it.
3. `validate_model` applies JSON scalar or array parameters and returns
   structured diagnostics.
4. `export_model` writes a bounded geometry artifact; `render_preview` writes a
   bounded PNG preview.

`validate_model` is asynchronous and its final result carries `diagnostics` and
`compiled_bytes`, not an artifact path: its temporary validation file is
removed. Inspect those diagnostics before moving on, and read an artifact path
only after `export_model` or `render_preview` has committed one.

Every call must carry the tool's required arguments. For the CLI, pass them as
the `--json` object; `--json` defaults to `{}`, so omitting it sends no arguments
and cannot start a path-taking job:

```bash
dccmcp call openscad.<instance-short>.openscad_pipeline__validate_model \
  --json '{"path":"models/enclosure.scad","parameters":{"width":120},"strict":true}' --wait
dccmcp call openscad.<instance-short>.openscad_pipeline__export_model \
  --json '{"source_path":"models/enclosure.scad","output_path":"build/enclosure.stl"}' --wait
```

`validate_model` requires `path`; `export_model` and `render_preview` require
`source_path` and `output_path`. All paths stay under
`DCC_MCP_OPENSCAD_ALLOWED_ROOTS`.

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

Repeat the poll call from the descriptor until the job is terminal. **Read an
artifact path only when the terminal status is `completed` and the result
contains `output_path`.** A `failed` job ends with an `error` and no `result`,
so there is no path to read. The `core_poll.tool` is a core built-in, not an
adapter tool: pass the `core_job_id` (not an adapter ID) to it. The `--wait`
flag above follows the descriptor for you and returns the terminal result.

`export_model` and `render_preview` re-read the committed artifact and compare
it with the byte size and SHA-256 recorded after the write. This detects a
missing artifact or a change made after that record; it does not detect output
OpenSCAD wrote incompletely before the record, though content checks catch some
of those cases (see [`write-contract.md`](write-contract.md)). `write_model_source`
is different: it compares the staged bytes with the submitted source before
publication and then checks the published file identity, as described in
[`source-authoring.md`](source-authoring.md).

Keep source and output paths under `DCC_MCP_OPENSCAD_ALLOWED_ROOTS`. Do not
send raw OpenSCAD command-line arguments or `-D` expressions through the tool
layer; encode parameters as JSON. For a direct service endpoint without the
gateway, `dcc-mcp-openscad doctor --json` checks only the local executable,
OpenSCAD runtime, and host version matrix; it does not probe the endpoint, so
it cannot detect a stopped service. No separate endpoint-readiness signal is
provided: confirm the endpoint is reachable before calling tools on it.
