# Codex 0.172.0 background work capture

The Linux capture came from a private test tab on 5 December 2026. The rollouts retain
the original record ordinals. The fixture replaces private paths and the spawn
prompt. The process snapshot omits the owner's parent. The fixture uses PPID 0
for that row.

| File | State |
| --- | --- |
| `rollout-root.jsonl` | Two completed turns. In the second, `exec` yielded cell 1. No `wait` collected it. |
| `rollout-subagent.jsonl` | Archimedes inherited a root start and a synthetic abort below ordinal 18. Its own turn starts at ordinal 19 and has no end. |
| `busy.json` | The owner holds both rollouts open for writing. The two MCP processes and the Code Mode host lead separate process groups in the owner's session. The capture has no live local hook. |
| `rollout-subagent-finished.jsonl` | The subagent completes its own turn at ordinal 59. |
| `after.json` | The same owner and children remain after the subagent and runtime cell finish. The root rollout adds no wait record, so the test reuses `rollout-root.jsonl` and cell 1 remains uncollected. |
| `rollout-root-collected.jsonl` | The root waits on cell 1 at ordinal 53 and receives `Script completed` at ordinal 55. The turn completes at ordinal 63. |
| `hook.json` | The Python hook leads its own session. The idle inhibitor and its sleep child share the owner's process group and session. |

Tests also use synthetic records for cases such as mismatched turn IDs, failed waits,
and children tagged as terminals.

- An embedded runtime must hold the root rollout open for writing. The check also reads
  the indexed rollouts of descendants at any depth without a held writer. A descendant
  with no indexed rollout is skipped. An unreadable indexed rollout blocks restart.
- The daemon path requires a live Codex daemon that holds the indexed root rollout open.
  It checks tagged terminals in the owner's process tree and in the daemon path.
- Every own response item must be within a recognised turn. Tagged user goal updates and
  Guardian's tagged developer reminder can appear between turns. A line without a final
  newline blocks restart.
  Joined Code Mode results must use a known status or dispatcher cancellation. A
  cancelled wait leaves the cell uncollected.
- A live host and an uncollected yield may still represent work when their timestamps
  disagree. An old open child turn also blocks restart. Legacy child history with no
  fork ordinal can contain copied parent work. An open turn or a cell that may be live
  in that history blocks restart without assigning it to the child.
- A local hook is a direct session-leader child without a nonempty `CODEX_TOOL_CALL_ID`.
  Ephemeral work with no indexed rollout, remote hooks, and hooks with no process can
  escape the check. Work can start between the check and the restart. macOS is unverified.
