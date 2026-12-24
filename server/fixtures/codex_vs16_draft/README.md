# Codex drafts with VS16 emoji in tmux 3.4 (B1677)

Each file is one real send, recorded with Codex 0.177.3 or 0.180.0 at 120 or 60 columns (2026-12-24):

- `message`: the text that Tether sent. `pasted`: the text that reached the box. They differ in `letter` and `space`.
- `empty`: the pane before the paste.
- `start`: the pane's rows where the copy of Codex's output starts. `output`: what Codex wrote after that.
- `capture`: tmux's last capture before Enter (or before the refusal). `cursor`: its column and row
  in that capture.

The session folder is replaced with `/tmp/wsample00`.
