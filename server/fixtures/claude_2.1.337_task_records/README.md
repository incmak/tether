# Claude Code 2.1.337 shell task records

Captured live on 5 Dec 2026. IDs, session IDs and paths are replaced with fixture values.

- `x-in-tasks.jsonl`: a background shell stopped with `x` in `/tasks`. Claude writes the start records and one `queue-operation` enqueue row. The notice is passive and has no `session-task` producer, even when it is delivered later.
- `killed.output`: the output file of a shell with no output after `x` in `/tasks`. Stopping the owner agent and Claude exit wrote the same footer.
- `exited-3.output`: a shell that exited with code 3.
- `killed-then-terminated.output`: a killed shell that printed after Claude wrote the footer (seen 5 Dec 2026).
- A rewind with "Restore conversation" left the shell running.
