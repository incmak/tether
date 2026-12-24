# Codex 0.180.0 drafts that wrap

These screens came from Codex 0.180.0 TUI panes in a private tmux on Linux (B1181).
Each one shows a pasted draft before Enter. `messages.json` holds the message for each screen.

Codex 0.180.0 wraps the textarea with the same code as 0.177.3, so Tether compares each row with
`codex_wrap.rows(message, pane width - 3)` and presses Enter only on an exact match.

- `two-rows-120`, `three-rows-60`, `tall-60`: 2, 3 and 13 rows.
- `long-word-60`: a token longer than the row, split across rows.
- `wide-60`, `wide-120`: Japanese text, a ZWJ emoji and curly quotes.
- `scrolled-paragraphs-120`: 979 characters in a 40-row pane. Codex shows the end of the draft and a dim `↑`.

The model name `probe-1` and the endpoint that never answers belong to the probe. The probe folders were
replaced with `/tmp/wsample00` (same width).
