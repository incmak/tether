# Codex 0.180.0 holds a long message

These screens came from Codex 0.180.0 TUI panes in a private tmux on Linux (B1680). The last number is the pane width.
The message has 1,200 characters. The box shows it as `[Pasted Content 1200 chars]`, and the preview shows its first
three rows and `…`.

- `queued`: Codex took Enter before its startup ended (a local MCP server answered after 14 seconds) and keeps the
  message in its own queue. No file holds the full text yet.
- `earlier`, `earlier-draft`, `earlier-queued`: the same startup with a short message already in the queue: the empty
  box, the pasted long message (Codex hides the hint row next to it), and both messages in the queue.
- `busy`: a turn runs a tool call, before the message.
- `steer`: the same turn after Enter. The transcript gets the message after the tool call. `history.jsonl` in the Codex
  home has the full text at once.

The model name `probe-1` belongs to the probe. The probe folders were replaced with `/tmp/wsample00` (same width).
