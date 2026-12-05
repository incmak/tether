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
  With no busy evidence, the guard returns cannot verify because the process check
  cannot account for all app-server threads and cells.
- Every own response item must be within a recognised turn. Tagged user goal updates and
  Guardian's tagged developer reminder can appear between turns. A line without a final
  newline blocks restart. Turn-scoped events must match a recognised turn. Codex can
  complete a terminal or record subagent activity after its originating turn ends.
  The parent review uses an explicit review entry item in place of a normal turn start.
- The check joins every tool output to an earlier call in its own rollout after the
  fork boundary. Only `exec` and `wait` results carry Code Mode status. A cancelled
  wait or an argument error leaves the cell pending. An unknown wait result blocks
  restart while the affected cell remains pending. A Code Mode `notify()` output
  carries arbitrary text and shares the original exec ID. An exec with an unknown
  outcome returns cannot verify.
- An open root turn returns cannot verify. An open child turn with a held writer
  reports busy. An open child turn without a writer returns cannot verify. A child
  rollout must carry its own turn end. An owner start time, host start time, terminal
  screen, or close result cannot substitute for that record.
- A successful v1 `close_agent` result in an ancestor's rollout can retire cells in
  the closed tree. A later tool call that names the tree in the same rollout, or a
  call in another rollout whose order cannot be proved, keeps the cells pending.
  A held writer also keeps the cells pending. A close never clears a turn. Legacy
  child history without a fork ordinal returns cannot verify when the guard cannot
  assign the turn or cell to its owner.
- A yielded cell stays pending until the guard sees its terminal wait or can apply
  the close rule. It stays pending if the guard sees no Code Mode host. The same
  wait can collect a live cell or report that it is missing. For an evicted v2
  subagent, a follow-up task can reload it and start a turn so it can wait.
- A local hook is a direct session-leader child without a nonempty `CODEX_TOOL_CALL_ID`.
  A direct Codex idle-inhibitor process reports a running turn. The inhibitor tracks
  the displayed chat. Its absence cannot prove all threads idle, even with
  `prevent_idle_sleep` enabled.
- Temporary `/side` chats can run without rollouts or spawn edges while the root
  looks idle. They can yield Code Mode cells and reopen agents. The guard returns
  cannot verify when visible evidence accounts for no busy work. It needs a
  read-only runtime snapshot that accounts for all threads and their cells to prove
  the tab idle. Work can start between the check and a restart. macOS is unverified.
