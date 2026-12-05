# Codex 0.172.0 pending inputs

These frames came from a throwaway Codex 0.172.0 TUI tab on Linux.
Each frame uses `tmux capture-pane -e -p`. The pane is 100 columns by
40 rows except where noted.

- `steer_pending.ansi` shows a pending steer during a streaming reply.
  There is no queue edit hint.
- `steer_long_and_queued.ansi` shows a steer that wraps onto three rows
  and fits without an ellipsis. A queued follow-up and the edit hint follow it.
- `steer_and_queued.ansi` shows a pending steer and a queued follow-up.
  The text of the pending steer starts with `rejected`.
- `steer_and_queued_60col.ansi` shows the same inputs at 60 columns.
  The pending steer header wraps onto a second row.
- `rejected_and_queued.ansi` shows a rejected steer and a queued follow-up.
  A detail row follows the `Compacting context` status.
- `rejected_and_queued_60col.ansi` shows the same inputs at 60 columns.
- `rejected_cut_url.ansi` shows two rejected steers and no edit hint.
  The first steer has an ellipsis after three rows. The second steer has
  an OSC 8 link whose visible URL ends at the pane edge.
- `rejected_cut_url_60col.ansi` shows the same steers at 60 columns.
  The pane edge cuts the URL earlier.
- `rejected_clipped_14rows.ansi` shows a pane with 14 rows. The preview
  loses the last line of the second steer and all of the third steer.
- `queued_after_steers_60col.ansi` shows only a queued follow-up and the
  edit hint at 60 columns.

A steer sent while Codex streams a long reply stays pending for about one
second. Steers sent during `/compact` or `/review` wait as rejected steers
until the turn ends. Codex runs a `sleep` tool call in a background
terminal and accepts the steer at once.

In a live sweep from 40 to 8 rows, the bottom pane filled the screen before
Codex started to cut rows from the bottom of the preview. In every clipped
frame, the status occupied screen row 0. In every frame with a row above
the status, the preview was complete.
