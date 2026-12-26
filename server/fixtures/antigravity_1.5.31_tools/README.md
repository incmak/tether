# Antigravity 1.5.31 tool calls and update_steps transcript fixture

Scrubbed Antigravity CLI 1.5.31 `transcript.jsonl` records covering:
- `update_steps` progress updates (JSON-encoded `steps` array, including a rewritten step)
- `read_file`, `edit_file` (single `Target`/`Replacement` and multi-edit `Edits`), `write_file`
- `run_command` with `toolSummary`, `exit_code: 0`, and non-zero `exit_code: 1`
- `search_web`, `manage_task`, `call_mcp_tool`, `list_resources`, `read_resource`, `invoke_subagent`
- Paired `GENERIC` tool result records (`DONE`, `ERROR`, `Created At:` / `Completed At:` headers) and a trailing pending call
- A `truncated_fields: ["tool_calls"]` `PLANNER_RESPONSE` with cut `write_file` `Content`, cut `edit_file` `Edits`, cut `edit_file` `Target`/`Replacement`, and cut `run_command` `CommandLine` ending in `\n<truncated N bytes>`

All paths are scrubbed to `/workspace/project` and no account emails or host names appear.
