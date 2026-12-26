# Codex 0.177.3: one space before the warning

These screens came from Codex 0.177.3 TUI panes in a private tmux on Linux (B1679). The last number is the pane width.
Codex puts its hints on the left of the last row and the warning on the right. When both just fit, one space separates
them: `← for agents ⚠ 1 warning · f2 to view` in 40 columns, and the same with `· ? for shortcuts` in 58 columns.

- `path-before`, `path-draft`, `path-sent`: an idle tab, the message `/etc/hosts says what` in the box, and the screen
  after Enter. The new title wraps in the status row in 40 columns.
- `tool-before`, `tool-draft`, `tool-sent`: a turn runs a tool call, the message `Reply with the single word OK.` in the
  box, and the screen after Enter, where Codex holds the message for the next tool call.

The model name `probe-1` belongs to the probe. The probe folders were replaced with `/tmp/wsample00` (same width).
