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
  the indexed rollouts of descendants at any depth without a held writer. A spawn edge
  with no thread row, rollout path, or readable file blocks restart. Edge status alone
  does not prove that a child closed.
- The daemon path requires an owner with no writable rollout descriptor and a live
  same-user daemon that holds the indexed root rollout open for writing. It checks
  tagged terminals in the owner's tree and in the trees of daemons with those writers.
  The check does not verify the Unix socket peer.
- Every own response item must be within a recognised turn. Tagged user goal updates and
  Guardian's tagged developer reminder can appear between turns. A line without a final
  newline blocks restart. Turn-scoped events must match a recognised turn. Codex can
  complete a terminal or record subagent activity after its originating turn ends.
  The parent review uses an explicit review entry item in place of a normal turn start.
- A Code Mode status without a matching call blocks restart. A cancelled wait or a
  wait that fails to parse its arguments leaves the cell pending. An unknown wait
  result blocks restart if a later terminal wait has not resolved the affected cell.
- Every uncollected yield stays pending. The owner start and the earliest recognised
  host start determine which cells to show first. The same wait can collect a live cell
  or confirm that a stale cell is missing. For an evicted v2 subagent, a follow-up task
  reloads it and starts a turn so it can wait.
- A successful v1 `close_agent` call result in the parent's history retires the closed
  child's open turn and cells when it follows the child's last own record and the child
  has no held writer. A completion item alone also occurs after failed closes.
  An old open child turn still blocks restart without that proof. Legacy child history
  with no fork ordinal can contain copied parent work. The check refuses to assign an
  open turn or pending cell from that history to the child.
- A local hook is a direct session-leader child without a nonempty `CODEX_TOOL_CALL_ID`.
  Remote hooks and hooks with no process can escape the check. A subagent with neither
  a persisted rollout nor a spawn edge has no external evidence. Detecting it requires
  a read-only snapshot from the owning Codex runtime, such as app-server
  `thread/loaded/list` once Tether tabs can expose a runtime snapshot. Work can start
  between the check and the restart. macOS is unverified.
