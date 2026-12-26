# Codex 0.180.0 while it starts

These screens came from Codex 0.180.0 TUI panes in a private tmux on Linux (B1364). The last number is the pane width.
A local MCP server that answers after 5 seconds kept the startup open.

Codex takes Enter while it starts. It keeps the message in the box, shows `Waiting for startup · esc cancel` in the
hint row, and sends the message once when startup ends.

- `starting`: the first startup screen. It has no status row.
- `status-row`: the full chat screen, which still waits for the session. The status row is above the hint.
- `empty-filled`: the startup box with no text, drawn as a filled box (B1684). Its only hint is `? for shortcuts`. It
  keeps a pasted picture path as text.
- `plain-path`: the chat screen with a picture path that was pasted into the startup box. The path stays text.

The model name `probe-1` belongs to the probe. The probe folders were replaced with `/tmp/wsample00` (same width).
