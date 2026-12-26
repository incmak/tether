# Codex 0.177.3: Plan mode

These screens came from Codex 0.177.3 TUI panes in a private tmux on Linux (B1699). The last number is the pane width.
Codex puts the Plan mode label on the right of the last row, with the warnings after it. One space can separate it from
the hints on the left. While a draft is typed, the label is the whole row.

- `idle`, `draft`: an idle tab with an empty box and with a typed draft.
- `busy`, `busydraft`: the same while a turn runs a tool call.
- `after`, `afterdraft`: the same after that turn.
- `send-draft`, `send-sent`: the message `Reply with the single word OK.` in the box, and the screen after Enter.

The model name `probe-1` belongs to the probe. The probe folders were replaced with `/tmp/wsample00` (same width).

`popup-*`: the `/model`, `/status` and `@sam` popups open, in Plan mode at 120 columns. `popup-normal-*`: the same in normal mode.

`picker-*` (B1716): the `/model` panels in Plan mode on the current model, `gpt-6.3-astra`. `effort` is the reasoning
level panel and `advanced` the Advanced Reasoning panel. Codex 0.180.0 says `enter scope` there; 0.177.3 says
`enter default`. `scope` (0.180.0 only) is the prompt after Enter on a level; Tether presses `s` and never opens it.
