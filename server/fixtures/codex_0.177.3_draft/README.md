# Codex 0.177.3 drafts that wrap

These screens came from Codex 0.177.3 TUI panes in a private tmux on Linux (B1358).
Each one shows a pasted draft before Enter. `messages.json` holds the message for each screen.

Codex 0.177.3 wraps the textarea with the same code as 0.172.0, so Tether compares each row with
`codex_wrap.rows(message, pane width - 3)` and presses Enter only on an exact match.

- `canary-approve-yes-120`, `canary-queue-60`: the two canary screens that first refused (2 rows each).
- `two-rows-120`, `three-rows-120`, `three-rows-60`, `tall-60`: 2, 3 and 13 rows.
- `long-word-120`, `long-word-60`: a token longer than the row, split across rows.
- `path-60`: a long path that wraps after `/`.
- `scrolled-60`: 923 characters in a 22-row pane. Codex shows the end of the draft, a dim `↑` in the
  last column, and no footer. Tether checks the visible tail and confirms the send in the transcript.

- `scrolled-paragraphs-120`: 979 characters in paragraphs, in a 40-row pane (B1426). The draft needs 25 rows and Codex
  shows 24. The older minimum row count gives 24, so Tether refused this draft. The folder name was replaced (same width).

The canary run folder was replaced with `~/.sample/codex-canary/work-20000101-000000-00000000` (same width).
The probe folders were replaced with `/tmp/wsample00` (same width).
