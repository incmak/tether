# Claude Code 2.1.346: turn ended, background agent still running (B1368)

Captured on a throwaway tab during "✻ Waiting for 1 background agent to finish".
The subagent ran three foreground 60 s sleeps.

- `bg_wait.txt`, `bg_wait.ansi`: the pane, idle composer, no spinner.
- `registry.json`: `~/.claude/sessions/<pid>.json`, trimmed. `status` stays `busy` for the whole wait;
  `statusUpdatedAt` (ms) is the prompt time. `claude agents --json` also said `busy`.
- `hook.json`: Tether's hook record, trimmed. The Stop hook fired: `busy` false, `reported_at` after the registry stamp.
  `stop_at` is the Stop time (the r1 hook state field: set only by a main Stop, cleared by any later turn event).
- `transcript.jsonl`: the transcript records from the turn's end into the wait, trimmed (message text and hook
  commands replaced). `stop_hook_summary`, then `turn_duration` with `pendingBackgroundAgentCount: 1`. In the wait
  Claude Code wrote only `file-history-snapshot` (of the ended turn), `data-flow-records` and `tools-used`.
  A new turn starts with `queue-operation`, a newer `file-history-snapshot`, or `user`.
