# Codex 0.177.3: the hint row during a /goal

These screens came from Codex 0.177.3 TUI panes in a private tmux on Linux (B1815). The last number is the pane width.
A goal puts its label on the right side of the hint row, for example `Pursuing goal (5s)`.

- `new`: the goal is less than 10 seconds old. `long`: 10 seconds or more, so in 40 columns `← for agents` does not fit.
- `stream`: Codex streams reply text (see `codex_0.177.3_streaming`). `paused`: after `/goal pause`.
- `before`: an empty box. `draft`: the message `Reply with OK.` in the box. `sent`: after Enter.

The model name `probe-1` belongs to the probe. The probe folders were replaced with `/tmp/wsample00` (same width).
