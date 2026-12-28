# Codex 0.177.3: the hint row while a reply streams

These screens came from Codex 0.177.3 TUI panes in a private tmux on Linux (B1694). The last number is the pane width.
While Codex streams reply text it draws no "Working" row. The hint row holds `esc to interrupt` instead.

- `text-before`: an empty box. In 40 columns Codex shortens the warning to `⚠ 1`.
- `text-draft`: the message `Reply with OK.` in the box. In 40 columns the queue hint is `tab to queue`.
- `text-sent`: after Enter. Codex holds the message for the next tool call.
- `picture-sent`: after Enter on a picture in an idle tab, while the short answer streams. Tether reported this
  delivered picture as unconfirmed.

The model name `probe-1` belongs to the probe. The probe folders were replaced with `/tmp/wsample00` (same width).
