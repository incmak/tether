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

The check can miss ephemeral subagents, recorders that have yet to open their rollout,
hooks through a remote executor, and queued hooks with no process. Work can start
between the last check and the restart. The new checks require an embedded runtime
with a writable root rollout. In the daemon-client path, work runs in the daemon and
Tether keeps its existing tagged terminal check. macOS was not checked.
